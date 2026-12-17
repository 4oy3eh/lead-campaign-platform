"""Which already-known companies of an e-mail import move to its source.

An imported list often names companies the database already has — from
OpenStreetMap, Overture or an earlier list. The import does not create them a
second time, so without this step they keep their old source and the campaign
filter for the list's source never finds them: the customer imports 3,000
call centres and can write to 300 of them.

``companies.source`` holds one value, so moving a company to the list's source
replaces where it came from. That is the right trade for a bulk map extract,
which nobody chose, and a judgement call for anything else. Hence one checkbox
per current source, bulk sources ticked in advance, the rest left to the user.
The tab records every change, so "undo the last import" restores the old
source.

The grouping is :func:`shared.email_leads.group_existing_by_source`; this module
is only the question.
"""
from __future__ import annotations

from typing import Optional, Sequence

from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from shared.email_leads import SourceGroup
from shared.i18n import tr
from shared.i18n_keys import K


class RetagSourcesDialog(QDialog):
    """Asks which current sources of known companies give way to the import's.

    Attributes:
        groups: The groups offered, in display order.
    """

    def __init__(
        self,
        groups: Sequence[SourceGroup],
        new_source: str,
        parent: Optional[QWidget] = None,
    ) -> None:
        """Build the dialog.

        Args:
            groups: Known companies grouped by current source; must not be
                empty.
            new_source: The source the import ran with.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self.groups = list(groups)
        self._boxes: list[QCheckBox] = []
        self.setWindowTitle(tr(K.import_.retag_title))
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        total = sum(len(group.ids) for group in self.groups)
        intro = QLabel(tr(K.import_.retag_text).format(n=total, source=new_source))
        intro.setWordWrap(True)
        layout.addWidget(intro)
        layout.addWidget(self._build_list(), 1)

        buttons = QDialogButtonBox()
        apply_btn = buttons.addButton(
            tr(K.import_.retag_apply),
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        apply_btn.setDefault(True)
        buttons.addButton(
            tr(K.import_.retag_skip),
            QDialogButtonBox.ButtonRole.RejectRole,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _build_list(self) -> QScrollArea:
        """Return the scrollable list with one checkbox per current source."""
        inner = QWidget()
        box = QVBoxLayout(inner)
        for group in self.groups:
            label = group.source or tr(K.import_.retag_no_source)
            check = QCheckBox(tr(K.import_.retag_row).format(source=label, n=len(group.ids)))
            check.setChecked(group.bulk)
            box.addWidget(check)
            self._boxes.append(check)
        box.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        scroll.setMinimumHeight(min(60 + 28 * len(self.groups), 320))
        return scroll

    def chosen_groups(self) -> list[SourceGroup]:
        """Return the groups whose checkbox is ticked.

        Returns:
            Ticked groups in display order; empty when none is.
        """
        return [
            group for group, check in zip(self.groups, self._boxes)
            if check.isChecked()
        ]
