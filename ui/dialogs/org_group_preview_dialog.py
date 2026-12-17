"""OrgGroupPreviewDialog — review name-prefix groups before excluding them.

Implements the "drop a company when the first N words of its name match
another" rule users ask for, but never applies it silently. On real data that
key is far too coarse: at N=3 over a 9.5k-row Verband export it collects 205
unrelated medical societies — ``Deutsche Gesellschaft für Musterkunde``,
``… für Beispielkunde``, ``… für Probekunde`` and 202 more — into a single group.

So the rule is exposed as a review step instead of a filter. The user picks N,
sees exactly which groups it produces and how many addresses each would cost,
ticks the groups that really are one organisation, and only those IDs leave
the dialog. Everything unticked is untouched.

The automatic counterpart is ``SameOrganisationDedup``, which keys on the
branch marker rather than a word count and needs no review.

The dialog is deliberately data-only: it receives rows and returns IDs, with
no DB or engine access, so it can be tested headlessly.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Iterable, Sequence

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shared.org_key import word_prefix
from shared.i18n import get_i18n
from shared.i18n_keys import K

i18n = get_i18n()

logger = logging.getLogger(__name__)

#: Company row as supplied by the caller: (id, name, website).
CompanyRow = tuple[int, str, str]

#: Word-count bounds offered for the prefix key.
_MIN_WORDS = 2
_MAX_WORDS = 8
_DEFAULT_WORDS = 4


class OrgGroupPreviewDialog(QDialog):
    """Review companies grouped by a shared name prefix.

    Args:
        rows: Candidate companies as ``(id, name, website)``.
        word_count: Initial number of leading words that must match.
        parent: Parent widget.
    """

    def __init__(
        self,
        rows: Sequence[CompanyRow],
        word_count: int = _DEFAULT_WORDS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._rows = list(rows)
        self._excluded_ids: set[int] = set()
        # Ticked prefixes are remembered here rather than read back off the
        # tree, so changing the word count and returning restores the user's
        # decisions instead of silently dropping them.
        self._ticked_keys: set[str] = set()

        self.setWindowTitle(
            i18n.t(K.org_group_preview.title)
        )
        self.resize(760, 520)
        self._build_ui(word_count)
        self._rebuild_groups()

    # -------------------------------------------------------------------------
    # UI
    # -------------------------------------------------------------------------

    def _build_ui(self, word_count: int) -> None:
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(i18n.t(K.org_group_preview.info)))

        picker = QHBoxLayout()
        picker.addWidget(QLabel(i18n.t(K.org_group_preview.word_count)))
        self._word_spin = QSpinBox()
        self._word_spin.setRange(_MIN_WORDS, _MAX_WORDS)
        self._word_spin.setValue(max(_MIN_WORDS, min(_MAX_WORDS, word_count)))
        self._word_spin.valueChanged.connect(self._rebuild_groups)
        picker.addWidget(self._word_spin)
        picker.addStretch()
        self._summary = QLabel("")
        picker.addWidget(self._summary)
        layout.addLayout(picker)

        self._tree = QTreeWidget()
        self._tree.setColumnCount(2)
        self._tree.setHeaderLabels([
            i18n.t(K.org_group_preview.col_name),
            i18n.t(K.org_group_preview.col_website),
        ])
        self._tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._tree.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self._tree)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # -------------------------------------------------------------------------
    # Grouping
    # -------------------------------------------------------------------------

    def _rebuild_groups(self) -> None:
        """Repopulate the tree for the current word count, preserving ticks.

        A group is re-ticked only when its exact prefix key comes back: a
        different word count produces genuinely different groups, and
        carrying a tick across them would exclude rows the user never saw.
        """
        previously_ticked = self._ticked_keys
        self._tree.blockSignals(True)
        self._tree.clear()

        groups = group_preview(self._rows, self._word_spin.value())
        for prefix, members in groups:
            parent = QTreeWidgetItem(self._tree)
            parent.setText(0, i18n.t(
                K.org_group_preview.group_label,
                prefix=prefix,
                n=len(members),
                d=len(members) - 1,
            ))
            parent.setFlags(parent.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            parent.setCheckState(
                0,
                Qt.CheckState.Checked if prefix in previously_ticked
                else Qt.CheckState.Unchecked,
            )
            parent.setData(0, Qt.ItemDataRole.UserRole, prefix)
            # Members after the first are the ones this group would skip.
            for index, (cid, name, website) in enumerate(members):
                child = QTreeWidgetItem(parent)
                kept = index == 0
                child.setText(0, i18n.t(K.org_group_preview.member_kept, name=name) if kept else i18n.t(K.org_group_preview.member_skipped, name=name))
                child.setText(1, website or "")
                child.setData(0, Qt.ItemDataRole.UserRole, cid)
                child.setDisabled(kept)

        self._tree.blockSignals(False)
        self._update_summary()

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        """Record the tick and recompute the summary."""
        del column  # same for every column; only the check state matters
        if item.parent() is not None:
            return
        prefix = item.data(0, Qt.ItemDataRole.UserRole)
        if item.checkState(0) == Qt.CheckState.Checked:
            self._ticked_keys.add(prefix)
        else:
            self._ticked_keys.discard(prefix)
        self._update_summary()

    def _update_summary(self) -> None:
        """Refresh the "would skip N of M" label."""
        self._summary.setText(i18n.t(
            K.org_group_preview.summary,
            groups=self._tree.topLevelItemCount(),
            n=len(self._collect_ids()),
        ))

    # -------------------------------------------------------------------------
    # Result
    # -------------------------------------------------------------------------

    def _collect_ids(self) -> set[int]:
        """Return the IDs the ticked groups would skip (every member but the first)."""
        ids: set[int] = set()
        for i in range(self._tree.topLevelItemCount()):
            parent = self._tree.topLevelItem(i)
            if parent.checkState(0) != Qt.CheckState.Checked:
                continue
            for j in range(1, parent.childCount()):
                ids.add(parent.child(j).data(0, Qt.ItemDataRole.UserRole))
        return ids

    def accept(self) -> None:
        """Freeze the ticked selection, then close."""
        self._excluded_ids = self._collect_ids()
        logger.info(
            "OrgGroupPreviewDialog: %d companies marked for manual exclusion",
            len(self._excluded_ids),
        )
        super().accept()

    def selected_ids(self) -> frozenset[int]:
        """Return the company IDs the user chose to skip.

        Returns:
            Frozen set, empty when the dialog was cancelled or nothing ticked.
        """
        return frozenset(self._excluded_ids)

    def word_count(self) -> int:
        """Return the word count the user settled on, for persistence."""
        return int(self._word_spin.value())


def group_preview(
    rows: Iterable[CompanyRow], word_count: int
) -> list[tuple[str, list[CompanyRow]]]:
    """Return the prefix groups for *rows* without constructing a dialog.

    Exposed for tests and for callers that want the counts before deciding
    whether opening the dialog is worthwhile.

    Args:
        rows: Candidate companies as ``(id, name, website)``.
        word_count: Number of leading words that must match.

    Returns:
        ``(prefix, members)`` pairs, largest group first.
    """
    buckets: dict[str, list[CompanyRow]] = defaultdict(list)
    for row in rows:
        key = word_prefix(row[1], word_count)
        if key:
            buckets[key].append(row)
    groups = [
        (key, sorted(members, key=lambda r: r[0]))
        for key, members in buckets.items()
        if len(members) > 1
    ]
    groups.sort(key=lambda kv: (-len(kv[1]), kv[0]))
    return groups
