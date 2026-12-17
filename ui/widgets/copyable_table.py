"""CopyableTableWidget — a QTableWidget you can read data out of.

Qt's own Ctrl+C on an item view copies **only the current cell**, whatever
else is selected. Two additions:

* **Copy the whole selection**, as tab-separated rows — a multi-cell block
  then pastes into Excel or Sheets as a proper grid instead of a single value.
* **A visible current cell.** With row selection turned on, the whole row is
  highlighted and nothing marks which cell has focus, so there is no way to
  tell what a single-cell copy would take.
"""
from __future__ import annotations

from PyQt6.QtCore import QModelIndex
from PyQt6.QtGui import QColor, QKeySequence, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
)

#: Outline colour for the focused cell. Matches the theme's accent blue; the
#: dark palette's own focus rectangle is effectively invisible against it.
_CURRENT_CELL_BORDER = "#2196F3"


class _CurrentCellDelegate(QStyledItemDelegate):
    """Draws an accent outline around the cell that Ctrl+C would copy."""

    def paint(
        self,
        painter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        """Paint the cell, then outline it when it is the current one.

        Args:
            painter: Active painter.
            option: Style options for this cell.
            index: Model index being painted.
        """
        super().paint(painter, option, index)

        view = self.parent()
        if view is None or not hasattr(view, "currentIndex"):
            return
        current = view.currentIndex()
        if not current.isValid() or current != index:
            return

        painter.save()
        pen = QPen(QColor(_CURRENT_CELL_BORDER))
        pen.setWidth(2)
        painter.setPen(pen)
        # Inset by one pixel so both edges of the 2px pen stay inside the cell.
        painter.drawRect(option.rect.adjusted(1, 1, -1, -1))
        painter.restore()


class CopyableTableWidget(QTableWidget):
    """Table that copies the whole selection and marks the current cell."""

    def __init__(self, rows: int = 0, columns: int = 0, parent=None) -> None:
        """Initialise the table and install the current-cell delegate.

        Args:
            rows: Initial row count.
            columns: Initial column count.
            parent: Optional parent widget.
        """
        super().__init__(rows, columns, parent)
        self.setItemDelegate(_CurrentCellDelegate(self))

    def keyPressEvent(self, event) -> None:
        """Handle Ctrl+C; everything else keeps the default behaviour.

        Args:
            event: The key event.
        """
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy_selection()
            event.accept()
            return
        super().keyPressEvent(event)

    def copy_selection(self) -> None:
        """Put the selection on the clipboard as tab-separated text.

        Falls back to the current cell when nothing is selected. Empty cells
        are preserved as empty columns so the grid keeps its shape, and hidden
        columns are skipped — copying something the user cannot see would be
        surprising.
        """
        ranges = self.selectedRanges()
        if not ranges:
            item = self.currentItem()
            if item is not None:
                QApplication.clipboard().setText(item.text())
            return

        lines: list[str] = []
        for selection in ranges:
            for row in range(selection.topRow(), selection.bottomRow() + 1):
                if self.isRowHidden(row):
                    continue
                cells = [
                    (self.item(row, col).text() if self.item(row, col) else "")
                    for col in range(selection.leftColumn(), selection.rightColumn() + 1)
                    if not self.isColumnHidden(col)
                ]
                lines.append("\t".join(cells))
        QApplication.clipboard().setText("\n".join(lines))
