"""Clickable path of the WZ tree's drill-down root: "Alle › N › 70 › 70.2"."""
from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from shared import wz_taxonomy
from shared.i18n import get_i18n
from shared.i18n_keys import K
from shared.wz_assignment import chain


class WZBreadcrumb(QWidget):
    """Path from the tree root to the current drill-down node.

    Signals:
        node_clicked(str): A path element was clicked: its code, or ``""``
            for the root ("all").

    Args:
        parent: Owner.
    """

    node_clicked = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)
        self._code = ""
        self.set_code("")

    def code(self) -> str:
        """The code the path ends at ("" = root)."""
        return self._code

    def set_code(self, code: str) -> None:
        """Show the path down to *code* ("" = root only)."""
        self._code = code
        while self._layout.count():
            item = self._layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        root = get_i18n().t(K.wz_tree.breadcrumb_root)
        self._add_button(root, "")
        for step in self._steps(code):
            sep = QLabel("›")
            self._layout.addWidget(sep)
            self._add_button(step, step)
        self._layout.addStretch()

    @staticmethod
    def _steps(code: str) -> list[str]:
        """Path codes to show (chain members collapse into their head)."""
        steps: list[str] = []
        skip: set[str] = set()
        for step in wz_taxonomy.path(code) if code else ():
            if step in skip:
                continue
            steps.append(step)
            skip.update(chain(step)[1:])
        return steps

    def _add_button(self, text: str, code: str) -> None:
        """One flat, clickable path element."""
        button = QPushButton(text)
        button.setFlat(True)
        button.setToolTip(wz_taxonomy.get_node(code).title if code else "")
        button.clicked.connect(lambda _checked=False, c=code: self.node_clicked.emit(c))
        self._layout.addWidget(button)

    def retranslate(self) -> None:
        """Re-render with the current language."""
        self.set_code(self._code)
