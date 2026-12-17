"""Profiles × WZ nodes as a table: the WZ tab's "Matrix" sub-tab.

Rows are the nodes of one level of the WZ 2025 tree (22 Abschnitte … 983
Unterklassen) or only the nodes some profile assigned; columns are the
company count and one tri-state check column per profile:

* checked — the profile assigned this node (or a member of its chain);
* checked, grey, not clickable — an ancestor covers it;
* partially checked — the profile assigned something below it.

Like the tree model it never saves: a click emits ``toggle_requested``.
"""
from __future__ import annotations

from collections.abc import Mapping

from PyQt6.QtCore import QAbstractTableModel, QModelIndex, Qt, pyqtSignal
from PyQt6.QtGui import QColor

from shared import wz_taxonomy
from shared.i18n import tr
from shared.i18n_keys import K
from shared.wz_assignment import WZAssignment, chain, coverage_by_node, partial_nodes

#: Level value meaning "only the nodes some profile assigned".
ASSIGNED_ONLY = 0
_FIXED_COLUMNS = 2  # code/title, companies


class WZMatrixModel(QAbstractTableModel):
    """Nodes of one level against all profiles.

    Signals:
        toggle_requested(str, str, bool): ``(profile_id, code, on)``.

    Args:
        count_of: Returns the company count of a code (the tab's tree model
            in its current count mode).
        parent: Owner.
    """

    toggle_requested = pyqtSignal(str, str, bool)

    def __init__(self, count_of, parent=None) -> None:
        super().__init__(parent)
        self._count_of = count_of
        self._level = 1
        self._codes: list[str] = []
        self._profiles: list[tuple[str, str]] = []
        self._assignments: dict[str, WZAssignment] = {}
        self._coverage: dict[str, frozenset[str]] = {}
        self._partial: dict[str, frozenset[str]] = {}
        self._rebuild_rows()

    # ------------------------------------------------------------------
    # Updates
    # ------------------------------------------------------------------

    def level(self) -> int:
        """The shown level (1–5) or :data:`ASSIGNED_ONLY`."""
        return self._level

    def set_level(self, level: int) -> None:
        """Show the nodes of another level (or only assigned nodes)."""
        self._level = level
        self.beginResetModel()
        self._rebuild_rows()
        self.endResetModel()

    def set_assignments(self, assignments: Mapping[str, WZAssignment],
                        profiles: list[tuple[str, str]]) -> None:
        """Show every profile's assignment; columns follow the profile list."""
        columns_changed = [p for _, p in profiles] != [p for _, p in self._profiles]
        if columns_changed or self._level == ASSIGNED_ONLY:
            self.beginResetModel()
        self._profiles = list(profiles)
        self._assignments = dict(assignments)
        self._coverage = coverage_by_node(self._assignments)
        self._partial = partial_nodes(self._assignments)
        if columns_changed or self._level == ASSIGNED_ONLY:
            self._rebuild_rows()
            self.endResetModel()
        else:
            self._emit_all()

    def refresh_counts(self) -> None:
        """Repaint the company column after the counts changed."""
        if self._codes:
            self.dataChanged.emit(self.index(0, 1), self.index(len(self._codes) - 1, 1))

    def _rebuild_rows(self) -> None:
        """The codes of the current level, in catalog order."""
        if self._level == ASSIGNED_ONLY:
            assigned = {code for a in self._assignments.values() for code in a.codes}
            self._codes = [n.code for n in wz_taxonomy.all_nodes() if n.code in assigned]
        else:
            self._codes = [n.code for n in wz_taxonomy.all_nodes() if n.level == self._level]

    def _emit_all(self) -> None:
        """``dataChanged`` over the whole table."""
        if self._codes:
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(len(self._codes) - 1, self.columnCount() - 1))

    def code_at(self, row: int) -> str:
        """Code of a row."""
        return self._codes[row] if 0 <= row < len(self._codes) else ""

    # ------------------------------------------------------------------
    # States
    # ------------------------------------------------------------------

    def state(self, profile_id: str, code: str) -> tuple[Qt.CheckState, bool]:
        """``(check state, inherited)`` of one cell."""
        assigned = set(self._assignments.get(profile_id, WZAssignment()).codes)
        rows = chain(code)
        if any(c in assigned for c in rows):
            return Qt.CheckState.Checked, False
        if profile_id in self._coverage.get(code, frozenset()):
            return Qt.CheckState.Checked, True
        if profile_id in self._partial.get(rows[-1] if rows else code, frozenset()):
            return Qt.CheckState.PartiallyChecked, False
        return Qt.CheckState.Unchecked, False

    # ------------------------------------------------------------------
    # QAbstractTableModel
    # ------------------------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        """Rows of the current level."""
        return 0 if parent.isValid() else len(self._codes)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        """Code/title, companies, one column per profile."""
        return 0 if parent.isValid() else _FIXED_COLUMNS + len(self._profiles)

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.ItemDataRole.DisplayRole):
        """Column titles: profile names after the fixed columns."""
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            if section == 0:
                return tr(K.wz_tree.col_name)
            if section == 1:
                return tr(K.wz_tree.col_companies)
            return self._profiles[section - _FIXED_COLUMNS][0]
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        """Profile cells are checkable unless an ancestor covers them."""
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() >= _FIXED_COLUMNS:
            profile_id = self._profiles[index.column() - _FIXED_COLUMNS][1]
            if not self.state(profile_id, self._codes[index.row()])[1]:
                flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        """Texts, counts and check states."""
        if not index.isValid():
            return None
        code = self._codes[index.row()]
        column = index.column()
        if column == 0:
            node = wz_taxonomy.get_node(code)
            if role == Qt.ItemDataRole.DisplayRole:
                return f"{code}  {node.title if node else ''}"
            if role == Qt.ItemDataRole.ToolTipRole:
                return wz_taxonomy.title_path(code)
            return None
        if column == 1:
            if role == Qt.ItemDataRole.DisplayRole:
                return f"{self._count_of(code):,}".replace(",", ".")
            if role == Qt.ItemDataRole.TextAlignmentRole:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return None
        profile_id = self._profiles[column - _FIXED_COLUMNS][1]
        state, inherited = self.state(profile_id, code)
        if role == Qt.ItemDataRole.CheckStateRole:
            return state
        if role == Qt.ItemDataRole.ForegroundRole and inherited:
            return QColor(128, 128, 128)
        if role == Qt.ItemDataRole.ToolTipRole and inherited:
            return tr(K.wz_tree.detail_inherited)
        return None

    def setData(self, index: QModelIndex, value, role: int = Qt.ItemDataRole.EditRole) -> bool:
        """A check click becomes ``toggle_requested``; nothing is stored."""
        if (role != Qt.ItemDataRole.CheckStateRole or not index.isValid()
                or index.column() < _FIXED_COLUMNS):
            return False
        profile_id = self._profiles[index.column() - _FIXED_COLUMNS][1]
        state = Qt.CheckState(value) if isinstance(value, int) else value
        self.toggle_requested.emit(profile_id, self._codes[index.row()],
                                   state == Qt.CheckState.Checked)
        return False
