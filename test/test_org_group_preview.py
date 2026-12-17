#!/usr/bin/env python3
"""Tests for the name-prefix group review dialog.

The grouping itself is pure (``group_preview``) and tested directly; the
dialog is exercised headlessly to confirm ticking a group yields exactly the
IDs that group would skip.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from ui.dialogs.org_group_preview_dialog import (  # noqa: E402
    OrgGroupPreviewDialog,
    group_preview,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


# Mirrors the shape of the real export: one true branch family plus a set of
# unrelated societies that merely share a formulaic prefix.
ROWS = [
    (1, "Deutsches Grünes Hilfswerk - Landesverband Hamburg e.V.", "https://verband-hh.example"),
    (2, "Deutsches Grünes Hilfswerk - Landesverband Hessen e.V.", "https://verband-he.example"),
    (3, "Deutsches Grünes Hilfswerk - Kreisverband Segeberg e.V.", "https://verband-se.example"),
    (4, "Deutsche Gesellschaft für Musterkunde e.V.", "https://musterkunde-gesellschaft.example"),
    (5, "Deutsche Gesellschaft für Beispielkunde e.V.", "https://beispielkunde-gesellschaft.example"),
    (6, "Bundesverband Einzelfall e.V.", "https://einzel.de"),
]


class TestGroupPreview:
    def test_groups_sorted_largest_first(self):
        groups = group_preview(ROWS, 3)
        assert groups[0][1][0][0] == 1          # DGH family, 3 members
        assert [len(m) for _, m in groups] == sorted(
            [len(m) for _, m in groups], reverse=True
        )

    def test_singletons_are_not_groups(self):
        groups = group_preview(ROWS, 3)
        flat = [cid for _, members in groups for cid, _, _ in members]
        assert 6 not in flat

    def test_unrelated_societies_do_group_at_n3(self):
        """The behaviour that makes this rule review-only rather than automatic."""
        groups = dict(group_preview(ROWS, 3))
        assert {cid for cid, _, _ in groups["deutsche gesellschaft für"]} == {4, 5}

    def test_higher_n_separates_them(self):
        groups = dict(group_preview(ROWS, 4))
        assert not any(k.startswith("deutsche gesellschaft für ") and len(v) > 1
                       for k, v in groups.items())

    def test_members_ordered_by_id(self):
        for _, members in group_preview(ROWS, 3):
            assert [m[0] for m in members] == sorted(m[0] for m in members)

    def test_empty_input(self):
        assert group_preview([], 3) == []


class TestDialog:
    def test_nothing_ticked_yields_no_ids(self, qapp):
        dlg = OrgGroupPreviewDialog(ROWS, word_count=3)
        dlg.accept()
        assert dlg.selected_ids() == frozenset()

    def test_ticking_a_group_skips_all_but_first(self, qapp):
        dlg = OrgGroupPreviewDialog(ROWS, word_count=3)
        top = dlg._tree.topLevelItem(0)          # DGH family, largest group
        top.setCheckState(0, Qt.CheckState.Checked)
        dlg.accept()
        assert dlg.selected_ids() == frozenset({2, 3})

    def test_cancel_yields_no_ids(self, qapp):
        dlg = OrgGroupPreviewDialog(ROWS, word_count=3)
        dlg._tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Checked)
        dlg.reject()
        assert dlg.selected_ids() == frozenset()

    def _tick(self, dlg, prefix: str) -> None:
        for i in range(dlg._tree.topLevelItemCount()):
            item = dlg._tree.topLevelItem(i)
            if item.data(0, Qt.ItemDataRole.UserRole) == prefix:
                item.setCheckState(0, Qt.CheckState.Checked)
                return
        raise AssertionError(f"group {prefix!r} not present")

    def test_changing_word_count_drops_groups_that_no_longer_exist(self, qapp):
        """A different N is a different grouping.

        At N=4 the DGH rows split into "… landesverband" and "… kreisverband".
        The N=3 group no longer exists, and the new groups are keys the user
        has not ticked, so nothing is excluded until they tick them.
        """
        dlg = OrgGroupPreviewDialog(ROWS, word_count=3)
        self._tick(dlg, "deutsches grünes hilfswerk")
        dlg._word_spin.setValue(4)
        assert "deutsches grünes hilfswerk landesverband" in dict(
            group_preview(ROWS, 4)
        )
        dlg.accept()
        assert dlg.selected_ids() == frozenset()

    def test_ticks_return_when_the_word_count_does(self, qapp):
        """Ticks live in the dialog, not the tree, so a round trip restores them."""
        dlg = OrgGroupPreviewDialog(ROWS, word_count=3)
        self._tick(dlg, "deutsches grünes hilfswerk")
        dlg._word_spin.setValue(5)
        dlg._word_spin.setValue(3)
        dlg.accept()
        assert dlg.selected_ids() == frozenset({2, 3})

    def test_word_count_is_reported_back(self, qapp):
        dlg = OrgGroupPreviewDialog(ROWS, word_count=3)
        dlg._word_spin.setValue(5)
        assert dlg.word_count() == 5
