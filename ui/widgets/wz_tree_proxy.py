"""Search, filters and sorting over :class:`~ui.widgets.wz_tree_model.WZTreeModel`.

Recursive filtering keeps the ancestors of every match visible, so a search
or the "unassigned" filter still shows where a row sits in the tree.

Search text is case- and umlaut-folded ("Krafträder", "kraftraeder" and
"KRAFTRADER" all match), and a query made of digits and dots matches code
prefixes, including the codes hidden inside a collapsed chain.
"""
from __future__ import annotations

import re
import unicodedata

from PyQt6.QtCore import QModelIndex, QSortFilterProxyModel, Qt
from PyQt6.QtGui import QFont

from shared import wz_taxonomy
from ui.widgets.wz_tree_model import ChainRole, CodeRole, CoverageRole, SortRole, UncoveredRole

FILTER_ALL = "all"
FILTER_UNASSIGNED = "unassigned"
FILTER_PROFILE = "profile"

_CODE_QUERY = re.compile(r"[0-9.]+")


def fold(text: str) -> str:
    """Case- and umlaut-insensitive form of a text, for matching.

    Args:
        text: Any text.

    Returns:
        Lowercase text with umlauts and their ``ae``/``oe``/``ue`` spellings
        mapped to the plain vowel and ``ß`` to ``ss``.
    """
    text = text.casefold().replace("ß", "ss")
    for spelled, plain in (("ae", "a"), ("oe", "o"), ("ue", "u")):
        text = text.replace(spelled, plain)
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


class WZTreeProxy(QSortFilterProxyModel):
    """Filters the WZ tree by text, assignment state and profile.

    Args:
        parent: Owner.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setRecursiveFilteringEnabled(True)
        self.setSortRole(SortRole)
        self.setDynamicSortFilter(False)
        self._query = ""
        self._code_query = ""
        self._mode = FILTER_ALL
        self._profile = ""
        self._titles: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def set_query(self, text: str) -> None:
        """Filter by a search text (empty = no text filter)."""
        text = text.strip()
        self._code_query = text.replace(".", "") if _CODE_QUERY.fullmatch(text) else ""
        self._query = fold(text)
        self.invalidateFilter()

    def query(self) -> str:
        """The folded search text."""
        return self._query

    def set_mode(self, mode: str, profile: str = "") -> None:
        """Filter by assignment: all rows, unassigned rows or one profile's rows.

        "Unassigned" keeps the rows that hold companies no profile covers.

        Args:
            mode: :data:`FILTER_ALL`, :data:`FILTER_UNASSIGNED` or
                :data:`FILTER_PROFILE`.
            profile: Profile id for :data:`FILTER_PROFILE`.
        """
        self._mode = mode
        self._profile = profile
        self.invalidateFilter()

    def mode(self) -> str:
        """The current assignment filter."""
        return self._mode

    def refresh(self) -> None:
        """Re-evaluate the filter after the source's data changed."""
        self.invalidateFilter()

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------

    def _folded_title(self, code: str) -> str:
        """Folded title of a code (cached)."""
        title = self._titles.get(code)
        if title is None:
            node = wz_taxonomy.get_node(code)
            title = fold(node.title) if node else ""
            self._titles[code] = title
        return title

    def matches_text(self, index: QModelIndex) -> bool:
        """Whether a source row itself matches the search text."""
        if not self._query:
            return False
        codes = index.data(ChainRole) or ()
        if self._code_query:
            return any(code.replace(".", "").startswith(self._code_query) for code in codes)
        if len(self._query) == 1:  # a single letter means a section code
            return codes[0].casefold() == self._query
        return any(self._query in self._folded_title(code) for code in codes)

    def _matches_mode(self, index: QModelIndex) -> bool:
        """Whether a source row passes the assignment filter."""
        if self._mode == FILTER_ALL:
            return True
        if self._mode == FILTER_UNASSIGNED:
            return (index.data(UncoveredRole) or 0) > 0
        return self._profile in (index.data(CoverageRole) or frozenset())

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        """Text and assignment filter; ancestors stay through recursion."""
        index = self.sourceModel().index(source_row, 0, source_parent)
        if not index.isValid():
            return False
        if self._query and not self.matches_text(index):
            return False
        return self._matches_mode(index)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        """Bold font for the rows that match the search text."""
        if (role == Qt.ItemDataRole.FontRole and index.column() == 0 and self._query
                and self.matches_text(self.mapToSource(index))):
            font = QFont()
            font.setBold(True)
            return font
        return super().data(index, role)

    def first_match(self) -> QModelIndex:
        """Proxy index of the first row (depth-first) matching the text."""
        stack = [QModelIndex()]
        while stack:
            parent = stack.pop(0)
            for row in range(self.rowCount(parent)):
                index = self.index(row, 0, parent)
                if self.matches_text(self.mapToSource(index)):
                    return index
                stack.append(index)
        return QModelIndex()

    def code_at(self, index: QModelIndex) -> str:
        """Head code of a proxy row ("" when invalid)."""
        return index.data(CodeRole) or "" if index.isValid() else ""
