"""Side panel of the WZ tab: one node's texts, counts and profile check boxes.

Shows the official catalog texts (*Einschlüsse*, *Umfasst ferner*,
*Ausschlüsse*) so the user knows what a code covers before assigning it, the
company and website counts, and one check box per profile, which lets one
code be given to several profiles without switching the tree's profile.
"""
from __future__ import annotations

from collections.abc import Mapping

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from shared import wz_taxonomy
from shared.i18n import tr
from shared.i18n_keys import K
from shared.wz_assignment import WZAssignment, chain, covers


def _fmt(value: int) -> str:
    """German thousands separator."""
    return f"{value:,}".replace(",", ".")


class WZNodeDetail(QScrollArea):
    """Details of the selected tree row.

    Signals:
        assign_requested(str, str, bool): ``(profile_id, code, on)`` from a
            profile check box.

    Args:
        parent: Owner.
    """

    assign_requested = pyqtSignal(str, str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setMinimumWidth(260)
        body = QWidget()
        self._layout = QVBoxLayout(body)
        self._title = QLabel()
        self._title.setWordWrap(True)
        self._title.setStyleSheet("font-size: 14px; font-weight: bold;")
        self._meta = QLabel()
        self._meta.setWordWrap(True)
        self._counts = QLabel()
        self._counts.setWordWrap(True)
        self._texts = QLabel()
        self._texts.setWordWrap(True)
        self._texts.setTextFormat(Qt.TextFormat.RichText)
        self._profiles_box = QGroupBox()
        self._profiles_layout = QVBoxLayout(self._profiles_box)
        for widget in (self._title, self._meta, self._counts, self._profiles_box, self._texts):
            self._layout.addWidget(widget)
        self._layout.addStretch()
        self.setWidget(body)
        self._code = ""
        self._boxes: dict[str, QCheckBox] = {}
        self.retranslate()

    def code(self) -> str:
        """The code shown ("" = nothing selected)."""
        return self._code

    def set_node(self, code: str, counts: tuple[int, int, int] | None,
                 assignments: Mapping[str, WZAssignment],
                 profiles: list[tuple[str, str]]) -> None:
        """Show one row.

        Args:
            code: Head code of the row ("" clears the panel).
            counts: ``(primary companies, any companies, websites)`` or None.
            assignments: ``profile_id → WZAssignment``.
            profiles: ``(name, profile_id)`` of every profile.
        """
        self._code = code
        node = wz_taxonomy.get_node(code) if code else None
        if node is None:
            self._title.setText(tr(K.wz_tree.detail_empty))
            for label in (self._meta, self._counts, self._texts):
                label.setText("")
            self._profiles_box.setVisible(False)
            return
        codes = chain(code)
        self._title.setText(f"{code}  {node.title}")
        self._meta.setText(f"{node.level_name} · " + " › ".join(codes))
        self._counts.setText(self._counts_text(counts))
        self._texts.setText(self._catalog_text(wz_taxonomy.get_node(codes[-1]) or node))
        self._fill_profiles(code, assignments, profiles)

    @staticmethod
    def _counts_text(counts: tuple[int, int, int] | None) -> str:
        """Counts paragraph."""
        if counts is None:
            return tr(K.wz_tree.loading)
        primary, any_, sites = counts
        return tr(K.wz_tree.detail_counts).format(primary=_fmt(primary), any=_fmt(any_),
                                             sites=_fmt(sites))

    @staticmethod
    def _catalog_text(node: wz_taxonomy.WZNode) -> str:
        """The catalog's explanation texts as small rich text."""
        parts = []
        for key, text in (
            (K.wz_tree.detail_includes, node.includes),
            (K.wz_tree.detail_also_includes, node.also_includes),
            (K.wz_tree.detail_excludes, node.excludes),
        ):
            if text:
                body = text.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>")
                parts.append(f"<p><b>{tr(key)}</b><br>{body}</p>")
        return "".join(parts)

    def _fill_profiles(self, code: str, assignments: Mapping[str, WZAssignment],
                       profiles: list[tuple[str, str]]) -> None:
        """One check box per profile (disabled when an ancestor covers it)."""
        while self._profiles_layout.count():
            item = self._profiles_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._boxes = {}
        rows = chain(code)
        for name, profile_id in profiles:
            assigned = assignments.get(profile_id, WZAssignment()).codes
            direct = any(c in assigned for c in rows)
            inherited = not direct and covers(assigned, code)
            box = QCheckBox(name)
            box.setChecked(direct or inherited)
            box.setEnabled(not inherited)
            if inherited:
                box.setToolTip(tr(K.wz_tree.detail_inherited))
            box.toggled.connect(
                lambda on, pid=profile_id: self.assign_requested.emit(pid, self._code, on))
            self._profiles_layout.addWidget(box)
            self._boxes[profile_id] = box
        self._profiles_box.setVisible(bool(profiles))

    def retranslate(self) -> None:
        """Texts in the current language."""
        self._profiles_box.setTitle(tr(K.wz_tree.detail_profiles))
        if not self._code:
            self._title.setText(tr(K.wz_tree.detail_empty))
