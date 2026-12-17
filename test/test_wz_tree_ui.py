"""The WZ-Branchen tab offscreen: tree model, proxy, assigning, detail.

No database: counts come from a ``WZCodeStore`` built in memory and the
assignment controller is a fake that keeps its data in a dict.
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt6.QtCore import QModelIndex, Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication(sys.argv)

from database.wz.code_store import WZCodeStoreBuilder  # noqa: E402
from shared.wz_assignment import WZAssignment, toggle_code  # noqa: E402
from ui.tabs.wz_tab import WZTab  # noqa: E402
from ui.widgets.wz_tree_model import COL_COMPANIES, CountRole, WZTreeModel  # noqa: E402
from ui.widgets.wz_tree_proxy import FILTER_UNASSIGNED, WZTreeProxy, fold  # noqa: E402
from workers.wz_code_loader import build_result  # noqa: E402


class FakeController:
    """ProfileWZController stand-in."""

    def __init__(self) -> None:
        self.data = {"p1": WZAssignment(("N",)), "p2": WZAssignment(("70.20.0",), "any")}
        self.saves = 0

    def all_assignments(self):
        return dict(self.data)

    def toggle(self, profile_id, code, on):
        current = self.data.get(profile_id, WZAssignment())
        self.data[profile_id] = WZAssignment(toggle_code(current.codes, code, on), current.match)
        self.saves += 1
        return self.data[profile_id]

    def set_match(self, profile_id, match):
        self.data[profile_id] = WZAssignment(self.data[profile_id].codes, match)
        self.saves += 1
        return self.data[profile_id]


def _result(rows=None, stale=False):
    builder = WZCodeStoreBuilder()
    builder.add_rows(rows or [
        (1, False, "a.de", "70.20.0", None, None, None),
        (2, False, "a.de", "70.20.0", None, None, None),
        (3, False, "b.de", "62.10.1", "70.20.0", None, None),
        (4, False, "c.de", "47.81.1", None, None, None),
    ])
    return build_result(builder.finalize(), None, stale=stale)


@pytest.fixture()
def tab():
    widget = WZTab(FakeController())
    widget.set_profiles([("Alpha", "p1"), ("Beta", "p2")], "p1")
    widget.set_result(_result())
    yield widget
    widget.deleteLater()


def _find(model, code: str) -> QModelIndex:
    return model.index_for(code)


# =========================================================================
# Model
# =========================================================================


def test_the_tree_has_22_sections_and_collapses_chains():
    model = WZTreeModel()
    assert model.rowCount() == 22
    index = _find(model, "70.2")
    assert index.isValid() and model.rowCount(index) == 0  # 70.2 › 70.20 › 70.20.0
    assert _find(model, "70.20.0") == index
    assert model.parent(index) == _find(model, "70")


def test_set_counts_changes_data_without_a_reset():
    model = WZTreeModel()
    resets, changes = [], []
    model.modelReset.connect(lambda: resets.append(1))
    model.dataChanged.connect(lambda *_: changes.append(1))
    model.set_counts(_result().counts)
    assert not resets and changes
    assert _find(model, "N").siblingAtColumn(COL_COMPANIES).data(CountRole) == 2
    model.set_counts(_result().counts, "any")
    assert model.count("70.20.0") == 3 and model.count("K") == 1


def test_a_check_click_requests_a_toggle_and_stores_nothing():
    model = WZTreeModel()
    model.set_assignments({"p1": WZAssignment(("70.2",))}, {"p1": "Alpha"}, "p1")
    requests = []
    model.toggle_requested.connect(lambda code, on: requests.append((code, on)))
    index = _find(model, "62")
    assert index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Unchecked
    assert model.setData(index, Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole) is False
    assert requests == [("62", True)]
    assert _find(model, "70").data(Qt.ItemDataRole.CheckStateRole) == \
        Qt.CheckState.PartiallyChecked
    assert _find(model, "70.20.0").data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked


def test_rows_under_an_assigned_ancestor_are_checked_but_not_toggleable():
    model = WZTreeModel()
    model.set_assignments({"p1": WZAssignment(("N",))}, {"p1": "Alpha"}, "p1")
    index = _find(model, "70")
    assert index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
    assert not model.flags(index) & Qt.ItemFlag.ItemIsUserCheckable


# =========================================================================
# Proxy
# =========================================================================


def test_fold_ignores_case_and_umlauts():
    assert fold("Krafträder") == fold("KRAFTRAEDER") == fold("kraftrader")


def test_search_finds_titles_and_code_prefixes_inside_chains():
    model = WZTreeModel()
    proxy = WZTreeProxy()
    proxy.setSourceModel(model)
    proxy.set_query("kraftwagen")
    assert proxy.rowCount() > 0
    assert proxy.first_match().isValid()
    proxy.set_query("70.20")
    match = proxy.first_match()
    assert proxy.code_at(match) == "70.2"  # the chain head
    proxy.set_query("47.8")
    assert proxy.code_at(proxy.first_match()) == "47.8"


def test_the_unassigned_filter_keeps_ancestors_of_matching_rows():
    model = WZTreeModel()
    model.set_counts(_result().counts)
    model.set_assignments({"p1": WZAssignment(("70.2",))}, {"p1": "Alpha"}, "p1")
    proxy = WZTreeProxy()
    proxy.setSourceModel(model)
    proxy.set_mode(FILTER_UNASSIGNED)
    sections = {proxy.code_at(proxy.index(r, 0)) for r in range(proxy.rowCount())}
    assert sections == {"K", "G"}  # N's companies are all covered by p1


# =========================================================================
# Tab
# =========================================================================


def test_checking_a_row_saves_for_the_selected_profile_and_emits(tab):
    emitted = []
    tab.assignments_changed.connect(emitted.append)
    tab.model().setData(_find(tab.model(), "62"), Qt.CheckState.Checked,
                        Qt.ItemDataRole.CheckStateRole)
    assert tab._ctrl.data["p1"].codes == ("62", "N")
    assert emitted == ["p1"]
    assert _find(tab.model(), "62").data(Qt.ItemDataRole.CheckStateRole) == \
        Qt.CheckState.Checked


def test_the_detail_panel_assigns_for_another_profile(tab):
    emitted = []
    tab.assignments_changed.connect(emitted.append)
    tab._detail.set_node("47.8", None, tab._ctrl.data, tab._profiles)
    tab._detail._boxes["p2"].setChecked(True)
    assert "47.8" in tab._ctrl.data["p2"].codes and emitted == ["p2"]


def test_the_match_combo_saves_per_profile(tab):
    tab.show_profile("p2", only_profile=False)
    assert tab._match_combo.currentData() == "any"
    tab._match_combo.setCurrentIndex(0)
    tab._on_match_changed(0)
    assert tab._ctrl.data["p2"].match == "primary"


def test_expansion_survives_a_count_refresh(tab):
    index = tab.proxy().mapFromSource(_find(tab.model(), "N"))
    tab.tree().expand(index)
    tab.set_result(_result([(9, False, "z.de", "70.20.0", None, None, None)]))
    assert tab.tree().isExpanded(tab.proxy().mapFromSource(_find(tab.model(), "N")))
    assert tab.model().count("N") == 1


def test_status_and_progress_texts(tab):
    tab.set_not_analysed(6)
    assert "4" in tab._progress_label.text() and "10" in tab._progress_label.text()
    tab.set_result(_result(stale=True))
    assert tab._loading


def test_drill_down_and_breadcrumb(tab):
    tab._set_root("N")
    assert tab._breadcrumb.code() == "N"
    assert tab.tree().rootIndex().isValid()
    tab._breadcrumb.node_clicked.emit("")
    assert not tab.tree().rootIndex().isValid()


def test_without_postgres_the_tab_shows_a_notice(tab):
    tab.set_available(False)
    assert tab._stack.currentIndex() == 1
    tab.set_available(True)
    assert tab._stack.currentIndex() == 0


# =========================================================================
# Main window hooks (stand-in window: no database, no scheduler)
# =========================================================================


def test_main_window_locks_filters_only_for_the_active_profile():
    from types import SimpleNamespace

    from ui import main_window

    applied = []
    window = SimpleNamespace(_get_active_profile_id=lambda: "p1",
                             _apply_wz_assignment=lambda: applied.append(1))
    main_window.MainWindow._on_wz_assignments_changed(window, "p2")
    assert applied == []
    main_window.MainWindow._on_wz_assignments_changed(window, "p1")
    assert applied == [1]


def test_main_window_rereads_codes_when_the_analysis_moved_on(monkeypatch, make_config):
    from types import SimpleNamespace

    from ui import main_window

    clock = iter([0.0, 300.0, 700.0, 700.0])
    monkeypatch.setattr(main_window.time, "monotonic", lambda: next(clock))
    starts = []
    window = SimpleNamespace(
        _wz_codes_read_at=None, _engine_loader=None,
        _wz_loader=SimpleNamespace(is_loading=lambda: False),
        config=make_config({}),
        _start_wz_codes_load=lambda analysed=None: starts.append(analysed))
    reload_codes = main_window.MainWindow._maybe_reload_wz_codes
    reload_codes(window, {"snapshot": {"coded": 10, "refused": 0}})   # baseline
    reload_codes(window, {"snapshot": {"coded": 20, "refused": 1}})   # 5 min: wait
    assert starts == []
    reload_codes(window, {"snapshot": {"coded": 30, "refused": 1}})   # 11.7 min: read
    assert starts == [31]


# =========================================================================
# Matrix, pulse, "Bearbeiten…"
# =========================================================================


def test_the_matrix_is_tri_state_per_profile(tab):
    from ui.widgets.wz_matrix_model import ASSIGNED_ONLY

    matrix = tab.matrix()
    assert matrix.rowCount() == 22 and matrix.columnCount() == 4  # name, count, 2 profiles
    n_row = [matrix.code_at(r) for r in range(22)].index("N")
    p1, p2 = matrix.index(n_row, 2), matrix.index(n_row, 3)
    assert p1.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
    assert p2.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.PartiallyChecked
    matrix.set_level(2)
    assert matrix.rowCount() == 87
    row_70 = [matrix.code_at(r) for r in range(87)].index("70")
    inherited = matrix.index(row_70, 2)
    assert inherited.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
    assert not matrix.flags(inherited) & Qt.ItemFlag.ItemIsUserCheckable
    matrix.set_level(ASSIGNED_ONLY)
    assert {matrix.code_at(r) for r in range(matrix.rowCount())} == {"N", "70.20.0"}


def test_a_matrix_click_saves_for_that_column_profile(tab):
    emitted = []
    tab.assignments_changed.connect(emitted.append)
    matrix = tab.matrix()
    g_row = [matrix.code_at(r) for r in range(matrix.rowCount())].index("G")
    matrix.setData(matrix.index(g_row, 3), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
    assert "G" in tab._ctrl.data["p2"].codes and emitted == ["p2"]
    assert matrix.index(g_row, 3).data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked


def test_assigning_in_the_tree_pulses_the_row(tab):
    tab.model().setData(_find(tab.model(), "62"), Qt.CheckState.Checked,
                        Qt.ItemDataRole.CheckStateRole)
    tab.model().set_pulse("62", 1.0)
    assert _find(tab.model(), "62").data(Qt.ItemDataRole.BackgroundRole) is not None
    tab.model().set_pulse("62", 0.0)
    assert _find(tab.model(), "62").data(Qt.ItemDataRole.BackgroundRole) is None


def test_edit_link_opens_the_tab_on_the_profile(tab):
    from types import SimpleNamespace

    from ui import main_window

    shown = []
    window = SimpleNamespace(tabs=SimpleNamespace(setCurrentWidget=shown.append), wz_tab=tab,
                             _get_active_profile_id=lambda: "p2")
    main_window.MainWindow._open_wz_tab(window)
    assert shown == [tab] and tab.selected_profile() == "p2"
    assert tab.proxy().mode() == "profile"


def test_a_broken_assignment_shows_an_error_and_locks_the_match_combo(tab):
    from shared.wz_assignment import ERROR_CORRUPT_FILE, invalid

    tab._ctrl.data["p2"] = invalid(ERROR_CORRUPT_FILE)
    tab.show_profile("p2", only_profile=False)
    assert not tab._error_label.isHidden() and "⚠" in tab._error_label.text()
    assert not tab._match_combo.isEnabled()
    tab.show_profile("p1", only_profile=False)
    assert tab._error_label.isHidden() and tab._match_combo.isEnabled()


def test_main_window_fails_closed_when_the_assignment_cannot_be_read():
    from types import SimpleNamespace

    from ui import main_window

    locked = []
    widget = SimpleNamespace(set_locked_wz=lambda *args: locked.append(args))

    def broken(_profile_id):
        raise OSError("disk gone")

    window = SimpleNamespace(
        _get_active_profile_id=lambda: "p1",
        _wz_ctrl=SimpleNamespace(get=broken),
        sending_tab=SimpleNamespace(_filter_widget=widget),
        contact_forms_tab=SimpleNamespace(_filter_widget=widget))
    main_window.MainWindow._apply_wz_assignment(window)
    assert locked and all(args[2] == "unreadable" for args in locked)
