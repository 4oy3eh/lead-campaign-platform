"""Qt item model of the WZ 2025 tree for the WZ tab.

The 2,030 catalog nodes are built once into rows; *durchlaufende* chains
(``70.2 › 70.20 › 70.20.0``) are one row. Counts and profile assignments
change later through :meth:`WZTreeModel.set_counts` and
:meth:`WZTreeModel.set_assignments`, which emit ``dataChanged`` only — never a
reset — so expansion, selection and the drill-down root survive a refresh.

The model never saves anything: a click on a check box emits
``toggle_requested(code, on)`` and the tab decides.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from PyQt6.QtCore import QAbstractItemModel, QModelIndex, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont

from database.wz.code_store import WZCounts, WZNodeIndex
from shared import wz_taxonomy
from shared.i18n import tr
from shared.i18n_keys import K
from shared.wz_assignment import (
    MATCH_ANY,
    WZAssignment,
    chain,
    coverage_by_node,
    display_children,
    partial_nodes,
)

COL_NAME, COL_COMPANIES, COL_PROFILES = 0, 1, 2
_COLUMNS = 3

#: Head code of the row.
CodeRole = Qt.ItemDataRole.UserRole + 1
#: Companies at the row for the current count mode (int).
CountRole = Qt.ItemDataRole.UserRole + 2
#: Largest count among the row's siblings (int, for the bar width).
SiblingMaxRole = Qt.ItemDataRole.UserRole + 3
#: Profile ids covering the row (frozenset).
CoverageRole = Qt.ItemDataRole.UserRole + 4
#: Websites at the row for the current count mode (int).
SitesRole = Qt.ItemDataRole.UserRole + 5
#: Sort key of the row for its column.
SortRole = Qt.ItemDataRole.UserRole + 6
#: Every code of the row's chain (tuple, for search).
ChainRole = Qt.ItemDataRole.UserRole + 7
#: Companies at the row that no profile covers (int).
UncoveredRole = Qt.ItemDataRole.UserRole + 8


@dataclass(eq=False)
class _Row:
    """One tree row: a node, or a collapsed chain of nodes."""

    codes: tuple[str, ...]
    parent: Optional["_Row"]
    position: int
    order: int
    children: list["_Row"] = field(default_factory=list)

    @property
    def code(self) -> str:
        """Head code (what an assignment stores)."""
        return self.codes[0]


class WZTreeModel(QAbstractItemModel):
    """The WZ tree with counts and per-profile check states.

    Signals:
        toggle_requested(str, bool): The user (un)checked a row: head code
            and the new state, for the selected profile.

    Args:
        parent: Owner.
    """

    toggle_requested = pyqtSignal(str, bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._index = WZNodeIndex.default()
        self._root = _Row(codes=("",), parent=None, position=0, order=-1)
        self._by_code: dict[str, _Row] = {}
        self._build(self._root, None)
        self._counts: Optional[WZCounts] = None
        self._mode = "primary"
        self._assignments: dict[str, WZAssignment] = {}
        self._coverage: dict[str, frozenset[str]] = {}
        self._partial: dict[str, frozenset[str]] = {}
        self._profile: str = ""
        self._names: dict[str, str] = {}
        self._uncovered: dict[int, int] = {}  # id(row) -> companies no profile covers
        self._pulse: tuple[str, float] = ("", 0.0)  # (head code, strength 0..1)

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def _build(self, row: _Row, code: Optional[str]) -> None:
        """Create the rows under *row* recursively."""
        for position, head in enumerate(display_children(code)):
            child = _Row(codes=chain(head), parent=row, position=position,
                         order=self._index.index[head])
            row.children.append(child)
            for member in child.codes:
                self._by_code[member] = child
            self._build(child, head)

    def row_for(self, code: str) -> Optional[_Row]:
        """The row showing *code* (a chain member maps to its row)."""
        return self._by_code.get(code)

    def index_for(self, code: str, column: int = COL_NAME) -> QModelIndex:
        """Model index of the row showing *code* (invalid when unknown)."""
        row = self._by_code.get(code)
        if row is None:
            return QModelIndex()
        return self.createIndex(row.position, column, row)

    # ------------------------------------------------------------------
    # Updates
    # ------------------------------------------------------------------

    def set_counts(self, counts: Optional[WZCounts], mode: Optional[str] = None) -> None:
        """Show new counts (and optionally switch primary / any).

        Args:
            counts: Per-node counts, or None while nothing is loaded.
            mode: ``"primary"`` or ``"any"``; None keeps the current mode.
        """
        self._counts = counts
        if mode is not None:
            self._mode = mode
        self._recount_uncovered()
        self._emit_changed(COL_NAME, COL_PROFILES)

    def count_mode(self) -> str:
        """The current count mode."""
        return self._mode

    def set_assignments(self, assignments: Mapping[str, WZAssignment],
                        names: Mapping[str, str], selected: str) -> None:
        """Show every profile's assignment and the selected profile's checks.

        Args:
            assignments: ``profile_id → WZAssignment``.
            names: ``profile_id → display name``.
            selected: Profile whose check boxes the tree shows.
        """
        self._assignments = dict(assignments)
        self._names = dict(names)
        self._profile = selected
        self._coverage = coverage_by_node(self._assignments)
        self._partial = partial_nodes(self._assignments)
        self._recount_uncovered()
        self._emit_changed(COL_NAME, COL_PROFILES)

    def set_pulse(self, code: str, strength: float) -> None:
        """Highlight one row with a fading background (after assigning it).

        Args:
            code: Any code of the row ("" = none).
            strength: 0 (invisible) … 1 (full highlight).
        """
        row = self._by_code.get(code)
        previous = self._by_code.get(self._pulse[0])
        self._pulse = (row.code if row else "", strength)
        for changed in {id(r): r for r in (row, previous) if r is not None}.values():
            self.dataChanged.emit(self.createIndex(changed.position, 0, changed),
                                  self.createIndex(changed.position, _COLUMNS - 1, changed),
                                  [Qt.ItemDataRole.BackgroundRole])

    def _recount_uncovered(self) -> None:
        """Companies per row that no profile covers (sum over uncovered leaves).

        Exact for the main-activity count (additive); for "any codes" it is the
        sum over the uncovered child rows, which can count a company twice.
        """
        uncovered: dict[int, int] = {}

        def visit(row: _Row) -> int:
            child_sum = sum(visit(child) for child in row.children)
            if row is self._root:
                return child_sum
            if self._coverage.get(row.codes[-1]):
                value = 0
            elif row.children:
                value = child_sum
            else:
                value = self.count(row.code)
            uncovered[id(row)] = value
            return value

        visit(self._root)
        self._uncovered = uncovered

    def uncovered(self, code: str) -> int:
        """Companies under a row that no profile covers."""
        row = self._by_code.get(code)
        return self._uncovered.get(id(row), 0) if row else 0

    def _emit_changed(self, first: int, last: int) -> None:
        """``dataChanged`` for every sibling block of the tree."""
        stack = [self._root]
        while stack:
            row = stack.pop()
            if not row.children:
                continue
            parent = QModelIndex() if row is self._root else self.createIndex(
                row.position, 0, row)
            self.dataChanged.emit(self.index(0, first, parent),
                                  self.index(len(row.children) - 1, last, parent))
            stack.extend(row.children)

    # ------------------------------------------------------------------
    # Values
    # ------------------------------------------------------------------

    def node_codes(self) -> tuple[str, ...]:
        """Every catalog code in index order (matches the count arrays)."""
        return self._index.codes

    def count(self, code: str, sites: bool = False, mode: Optional[str] = None) -> int:
        """Companies (or websites) at a node.

        Args:
            code: Any catalog code.
            sites: Count websites instead of companies.
            mode: ``"primary"`` / ``"any"``; None = the current count mode.
        """
        if self._counts is None or code not in self._index.index:
            return 0
        counts = self._counts
        if (mode or self._mode) == MATCH_ANY:
            values = counts.sites_any if sites else counts.any
        else:
            values = counts.sites_primary if sites else counts.primary
        return int(values[self._index.index[code]])

    def counts_array(self) -> Optional[np.ndarray]:
        """The per-node company counts of the current mode (None if unloaded)."""
        if self._counts is None:
            return None
        return self._counts.any if self._mode == MATCH_ANY else self._counts.primary

    def coverage(self, code: str) -> frozenset[str]:
        """Profiles covering a row (by its tail, so chain members agree)."""
        row = self._by_code.get(code)
        return self._coverage.get(row.codes[-1], frozenset()) if row else frozenset()

    def check_state(self, row: _Row) -> tuple[Qt.CheckState, bool]:
        """The selected profile's check state of a row.

        Returns:
            ``(state, inherited)``: inherited = covered through an ancestor
            (shown checked but not toggleable here).
        """
        assignment = self._assignments.get(self._profile)
        if assignment is None:
            return Qt.CheckState.Unchecked, False
        codes = set(assignment.codes)
        if any(code in codes for code in row.codes):
            return Qt.CheckState.Checked, False
        if self._profile in self._coverage.get(row.code, frozenset()):
            return Qt.CheckState.Checked, True
        if self._profile in self._partial.get(row.codes[-1], frozenset()):
            return Qt.CheckState.PartiallyChecked, False
        return Qt.CheckState.Unchecked, False

    def _sibling_max(self, row: _Row) -> int:
        """Largest company count among a row's siblings."""
        siblings = row.parent.children if row.parent else [row]
        return max((self.count(sib.code) for sib in siblings), default=0)

    def _name_text(self, row: _Row) -> str:
        """Display text of the name column."""
        node = wz_taxonomy.get_node(row.code)
        return f"{row.code}  {node.title if node else ''}"

    def _name_tooltip(self, row: _Row) -> str:
        """Tooltip of the name column: chain, level, coverage."""
        node = wz_taxonomy.get_node(row.codes[-1])
        lines = [" › ".join(row.codes), node.level_name if node else ""]
        state, inherited = self.check_state(row)
        if inherited:
            owner = next((c for c in wz_taxonomy.path(row.code)
                          if c in set(self._assignments[self._profile].codes)), "")
            lines.append(tr(K.wz_tree.covered_by).format(code=owner))
        return "\n".join(line for line in lines if line)

    def _profiles_tooltip(self, row: _Row) -> str:
        """Tooltip of the profiles column: the covering profile names."""
        ids = self.coverage(row.code)
        names = sorted(self._names.get(pid, pid) for pid in ids)
        return "\n".join(names) or tr(K.wz_tree.no_profile)

    # ------------------------------------------------------------------
    # QAbstractItemModel
    # ------------------------------------------------------------------

    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        """Index of a child row."""
        parent_row = parent.internalPointer() if parent.isValid() else self._root
        if 0 <= row < len(parent_row.children) and 0 <= column < _COLUMNS:
            return self.createIndex(row, column, parent_row.children[row])
        return QModelIndex()

    def parent(self, index: QModelIndex = QModelIndex()) -> QModelIndex:  # type: ignore[override]
        """Parent of a row (the name column)."""
        if not index.isValid():
            return QModelIndex()
        row: _Row = index.internalPointer()
        if row.parent is None or row.parent is self._root:
            return QModelIndex()
        return self.createIndex(row.parent.position, 0, row.parent)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        """Number of child rows."""
        if parent.isValid() and parent.column() != 0:
            return 0
        row = parent.internalPointer() if parent.isValid() else self._root
        return len(row.children)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        """Three columns: name, companies, profiles."""
        return _COLUMNS

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.ItemDataRole.DisplayRole):
        """Column titles."""
        if orientation != Qt.Orientation.Horizontal or role != Qt.ItemDataRole.DisplayRole:
            return None
        keys = (K.wz_tree.col_name, K.wz_tree.col_companies, K.wz_tree.col_profiles)
        return tr(keys[section]) if 0 <= section < _COLUMNS else None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        """Selectable rows; the name column is checkable for the profile."""
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == COL_NAME and self._profile:
            _, inherited = self.check_state(index.internalPointer())
            if not inherited:
                flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        """Values per role (see the module-level role constants)."""
        if not index.isValid():
            return None
        row: _Row = index.internalPointer()
        column = index.column()
        if role == CodeRole:
            return row.code
        if role == ChainRole:
            return row.codes
        if role == CountRole:
            return self.count(row.code)
        if role == SitesRole:
            return self.count(row.code, sites=True)
        if role == SiblingMaxRole:
            return self._sibling_max(row)
        if role == CoverageRole:
            return self.coverage(row.code)
        if role == UncoveredRole:
            return self._uncovered.get(id(row), 0)
        if role == SortRole:
            return self._sort_key(row, column)
        if role == Qt.ItemDataRole.BackgroundRole and self._pulse[1] > 0 \
                and row.code == self._pulse[0]:
            return QColor(76, 175, 80, int(110 * self._pulse[1]))
        if column == COL_NAME:
            return self._name_data(row, role)
        if column == COL_COMPANIES:
            return self._companies_data(row, role)
        if column == COL_PROFILES and role == Qt.ItemDataRole.ToolTipRole:
            return self._profiles_tooltip(row)
        return None

    def _sort_key(self, row: _Row, column: int) -> int:
        """Catalog order for the name column, counts for the others."""
        if column == COL_COMPANIES:
            return self.count(row.code)
        if column == COL_PROFILES:
            return len(self.coverage(row.code))
        return row.order

    def _name_data(self, row: _Row, role: int):
        """Roles of the name column."""
        if role == Qt.ItemDataRole.DisplayRole:
            return self._name_text(row)
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._name_tooltip(row)
        if role == Qt.ItemDataRole.CheckStateRole and self._profile:
            return self.check_state(row)[0]
        if role == Qt.ItemDataRole.ForegroundRole and self.check_state(row)[1]:
            return QColor(128, 128, 128)
        if role == Qt.ItemDataRole.FontRole and len(row.codes[0]) == 1:
            font = QFont()
            font.setBold(True)
            return font
        return None

    def _companies_data(self, row: _Row, role: int):
        """Roles of the companies column."""
        if role == Qt.ItemDataRole.DisplayRole:
            return f"{self.count(row.code):,}".replace(",", ".")
        if role == Qt.ItemDataRole.ToolTipRole:
            return tr(K.wz_tree.count_tip).format(
                companies=f"{self.count(row.code):,}".replace(",", "."),
                sites=f"{self.count(row.code, sites=True):,}".replace(",", "."))
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def setData(self, index: QModelIndex, value, role: int = Qt.ItemDataRole.EditRole) -> bool:
        """A check box click becomes ``toggle_requested``; nothing is stored."""
        if (role != Qt.ItemDataRole.CheckStateRole or not index.isValid()
                or index.column() != COL_NAME or not self._profile):
            return False
        row: _Row = index.internalPointer()
        state = Qt.CheckState(value) if isinstance(value, int) else value
        self.toggle_requested.emit(row.code, state == Qt.CheckState.Checked)
        return False
