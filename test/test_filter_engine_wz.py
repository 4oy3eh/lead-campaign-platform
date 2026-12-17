"""The campaign filter's WZ 2025 rule, its refresh policy and the filter row.

Covers ``WZCodeRule`` (primary vs any, a section letter as the target, not
analysed / refused / not loaded all excluded, inactive without codes),
``FilterEngine.set_wz_store`` (count changes without a company reload, load()
re-aligns), the WZ marginal split, the reload policy, the loader's result
building, and ``CampaignFilterWidget.set_locked_wz`` (codes reach
``get_filters()`` but never ``get_state()``).
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from controllers.wz_service_controller import analysed_sites, should_reload_wz_codes  # noqa: E402
from database.columnar_store import CompanyColumnStore  # noqa: E402
from database.filter_engine import CompanyRecord, EngineParams, FilterEngine  # noqa: E402
from database.wz.code_store import WZCodeStoreBuilder  # noqa: E402
from workers.wz_code_loader import build_result  # noqa: E402


def _record(company_id: int, website: str = "", junk: bool = False) -> CompanyRecord:
    return CompanyRecord(
        id=company_id, email=f"info@{company_id}.de",
        website=website or f"https://{company_id}.de",
        ceo_name="Anna Schmidt", ceo_gender="Frau", country="DE",
        plz="10115", city="Berlin", industry="Beratung",
        industry_ai_category="", industry_ai_subcategory="",
        phone="", address_key=f"10115|berlin|weg{company_id}", source="test",
        junk=junk, has_form_ready=False, name=f"Firma {company_id}",
    )


class _FakeDB:
    def __init__(self, records):
        self._records = {r.id: r for r in records}

    @property
    def filter_data(self):
        """This fake also plays the ``db.filter_data`` repository."""
        return self

    def load_filter_data(self):
        return dict(self._records)

    def load_filter_data_columnar(self):
        return CompanyColumnStore.from_records(self.load_filter_data())

    def load_sent_history(self, profile_id):
        return {}

    def load_sent_history_all_profiles(self):
        return {}


#: 1 consulting, 2 software with consulting as secondary, 3 refused,
#: 4 not analysed, 5 retail.
WZ_ROWS = [
    (1, False, "1.de", "70.20.0", None, None, None),
    (2, False, "2.de", "62.10.1", "70.20.0", None, None),
    (3, False, "3.de", None, None, None, None),
    (5, False, "5.de", "47.81.1", None, None, None),
]


def _wz_store(rows=WZ_ROWS):
    builder = WZCodeStoreBuilder()
    builder.add_rows(rows)
    return builder.finalize()


def _engine(with_wz: bool = True) -> FilterEngine:
    engine = FilterEngine()
    if with_wz:
        engine.set_wz_store(_wz_store())
    engine.load(_FakeDB([_record(i) for i in range(1, 6)]), profile_id="p1")
    return engine


def _params(codes, match="primary") -> EngineParams:
    return EngineParams(campaign_type="email", profile_id="p1", require_ceo=False,
                        exclude_contacted_months=None, filter_wz_codes=list(codes),
                        wz_match=match)


def _included(engine: FilterEngine, params: EngineParams) -> list[int]:
    engine.recompute_all(params)
    return engine.get_included()


def test_primary_takes_only_the_main_activity():
    assert _included(_engine(), _params(["70.2"])) == [1]


def test_any_takes_secondary_activities_too():
    assert _included(_engine(), _params(["70.2"], "any")) == [1, 2]


def test_a_section_letter_covers_its_whole_subtree():
    assert _included(_engine(), _params(["N", "G"])) == [1, 5]


def test_without_codes_the_rule_is_inactive():
    engine = _engine()
    assert _included(engine, _params([])) == [1, 2, 3, 4, 5]
    assert engine.raw_excluded("wz_codes") is None and engine.wz_marginal() is None


def test_without_wz_data_an_active_rule_excludes_everything():
    engine = _engine(with_wz=False)
    assert _included(engine, _params(["N"])) == []
    assert not engine.has_wz


def test_a_broken_assignment_excludes_everything():
    engine = _engine()
    params = _params([])
    params.wz_invalid = True
    assert _included(engine, params) == []
    assert engine.wz_marginal()[0] == 5
    params = EngineParams.from_filter_widget({"wz_invalid": True, "require_ceo": False,
                                              "exclude_contacted_months": None},
                                             campaign_type="email", profile_id="p1")
    assert params.wz_invalid and _included(engine, params) == []


def test_set_wz_store_changes_the_count_without_a_company_reload():
    engine = _engine(with_wz=False)
    params = _params(["N"])
    assert _included(engine, params) == []
    engine.set_wz_store(_wz_store())
    assert _included(engine, params) == [1]
    engine.set_wz_store(_wz_store([(4, False, "4.de", "70.20.0", None, None, None)]))
    assert _included(engine, params) == [4]


def test_load_realigns_the_codes_to_the_new_companies():
    engine = _engine()
    engine.load(_FakeDB([_record(i) for i in range(1, 8)]), profile_id="p1")
    assert engine.has_wz and _included(engine, _params(["N"])) == [1]
    assert engine.wz_not_analysed() == 3  # 4, 6, 7


def _arrives_while_aligning(engine, store, newer):
    """The WZ loader hands *newer* over while a reload aligns *store*.

    ``FilterEngine.load`` runs off the GUI thread and aligns the snapshot it
    saw when it started; this lands the newer one exactly then.
    """
    original = store.aligned_to

    def aligned_to(company_store):
        engine.set_wz_store(newer)
        return original(company_store)

    store.aligned_to = aligned_to


def test_a_snapshot_arriving_during_a_reload_is_aligned_afterwards():
    engine = _engine(with_wz=False)
    first = _wz_store()
    engine.set_wz_store(first)
    newer = _wz_store([(4, False, "4.de", "70.20.0", None, None, None)])
    _arrives_while_aligning(engine, first, newer)
    engine.load(_FakeDB([_record(i) for i in range(1, 6)]), profile_id="p1")
    # The reload aligned the snapshot it saw when it started: stale codes.
    assert engine.wz_store is newer and _included(engine, _params(["N"])) == [1]
    assert engine.realign_wz_if_stale() is True
    assert _included(engine, _params(["N"])) == [4]
    assert engine.realign_wz_if_stale() is False  # aligned now: nothing to do


def test_without_a_newer_snapshot_nothing_is_realigned():
    engine = _engine()
    engine.load(_FakeDB([_record(i) for i in range(1, 6)]), profile_id="p1")
    assert engine.realign_wz_if_stale() is False
    assert _engine(with_wz=False).realign_wz_if_stale() is False


def test_the_main_window_realigns_after_an_engine_load():
    from types import SimpleNamespace

    from ui import main_window

    refreshed, engine = [], SimpleNamespace(realign_wz_if_stale=lambda: True,
                                            wz_not_analysed=lambda: 3)
    widget = SimpleNamespace(set_mode=lambda *a: None, set_engine=lambda *a: None)
    window = SimpleNamespace(
        _hide_busy=lambda: None, _get_active_profile_id=lambda: "p1",
        _get_active_profile=lambda: "P", _filter_engine=engine,
        sending_tab=SimpleNamespace(_filter_widget=widget),
        contact_forms_tab=SimpleNamespace(_filter_widget=widget),
        _refresh_filter_counts=lambda: refreshed.append(1),
        wz_tab=SimpleNamespace(set_not_analysed=lambda n: refreshed.append(n)),
        _sent_history=SimpleNamespace(requests=0, release=lambda: None),
        _engine_load_requests=0)
    main_window.MainWindow._on_engine_loaded(window)
    assert refreshed == [1, 3]


def test_the_marginal_says_how_many_are_not_analysed_yet():
    engine = _engine()
    engine.recompute_all(_params(["N"]))
    # 2 (software), 3 (refused), 4 (not analysed), 5 (retail) are excluded.
    assert engine.wz_marginal() == (4, 1)


def test_forgetting_the_codes_forgets_them_in_the_loaded_rows():
    engine = _engine()
    engine.set_wz_store(None)
    assert engine.has_wz is False
    assert _included(engine, _params(["N"])) == []


def test_codes_aligned_off_the_gui_thread_are_used_for_their_own_rows():
    engine = _engine(with_wz=False)
    store = _wz_store()
    aligned = store.aligned_to(engine.company_store)
    engine.set_wz_store(store, aligned, engine.company_store)
    assert engine._ctx.wz is aligned


def test_codes_aligned_for_other_rows_are_aligned_again():
    engine = _engine(with_wz=False)
    store = _wz_store()
    other_rows = CompanyColumnStore.from_records({r.id: r for r in map(_record, range(1, 4))})
    stale = store.aligned_to(other_rows)
    engine.set_wz_store(store, stale, other_rows)
    assert engine._ctx.wz is not stale
    assert _included(engine, _params(["N"])) == [1]


def test_without_a_pre_aligned_snapshot_the_engine_aligns_it():
    engine = _engine(with_wz=False)
    engine.set_wz_store(_wz_store(), None, engine.company_store)
    assert engine.has_wz and _included(engine, _params(["N"])) == [1]


def test_new_codes_drop_the_old_wz_result_at_once():
    engine = _engine()
    engine.recompute_all(_params(["N"]))
    assert engine.count() == 1
    engine.set_wz_store(_wz_store([(4, False, "4.de", "70.20.0", None, None, None)]))
    # Not recomputed yet: the stale WZ mask must not be counted any more.
    assert engine.count() == 5


def test_nothing_is_pending_before_a_load():
    assert FilterEngine().wz_not_analysed() is None


def test_the_wz_marginal_counts_only_what_wz_alone_excludes():
    engine = _engine()
    params = _params(["N"])
    params.manual_excluded_ids = frozenset({1})
    engine.recompute_all(params)
    assert engine.wz_marginal() == (4, 1)


def test_without_wz_data_the_whole_marginal_is_not_analysed():
    engine = _engine(with_wz=False)
    engine.recompute_all(_params(["N"]))
    assert engine.wz_marginal() == (5, 5)


def test_a_dropped_wz_mask_has_no_marginal():
    engine = _engine()
    engine.recompute_all(_params(["N"]))
    engine.invalidate()
    assert engine.wz_marginal() == (0, 0)


def test_filter_widget_keys_reach_the_engine_params():
    params = EngineParams.from_filter_widget(
        {"filter_wz_codes": ["N"], "wz_match": "any"}, "forms", "p1")
    assert params.filter_wz_codes == ["N"] and params.wz_match == "any"
    assert EngineParams.from_filter_widget({}, "email", "p1").wz_match == "primary"


@pytest.mark.parametrize("analysed, at_load, minutes, busy, expected", [
    (100, 50, 11, False, True),
    (100, 50, 9, False, False),     # too soon
    (100, 100, 60, False, False),   # nothing new
    (100, 50, 60, True, False),     # busy
    (None, 50, 60, False, False),   # no service snapshot
    (40, 50, 60, False, True),      # a restarted service counts again
])
def test_reload_policy(analysed, at_load, minutes, busy, expected):
    assert should_reload_wz_codes(analysed, at_load, minutes, busy, 10) is expected


def test_analysed_sites_reads_the_service_snapshot():
    assert analysed_sites({"snapshot": {"coded": 7, "refused": 2}}) == 9
    assert analysed_sites({"snapshot": None}) is None
    assert analysed_sites(None) is None


def test_the_loader_result_aligns_and_counts():
    engine = _engine(with_wz=False)
    result = build_result(_wz_store(), engine.company_store, stale=False)
    assert result.counts.not_analysed == 1 and result.counts.companies == 4
    engine.set_wz_store(result.store, result.aligned, result.aligned_store)
    assert result.aligned_store is engine.company_store
    assert _included(engine, _params(["K"])) == [2]


# =========================================================================
# The filter row (offscreen Qt)
# =========================================================================

@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_locked_codes_enter_get_filters_but_never_get_state(qapp):
    from ui.widgets.campaign_filter_widget import CampaignFilterWidget

    widget = CampaignFilterWidget()
    widget.set_locked_wz(["N", "47.8"], "any")
    filters = widget.get_filters()
    assert filters["filter_wz_codes"] == ["N", "47.8"] and filters["wz_match"] == "any"
    state = widget.get_state()
    assert not any("wz" in key for key in state)
    assert "47.8" in widget._wz_chips.text()

    edits: list[bool] = []
    widget.wz_edit_requested.connect(lambda: edits.append(True))
    widget._wz_edit_btn.click()
    assert edits == [True]


def test_the_filter_row_shows_the_wz_marginal(qapp):
    from ui.widgets.campaign_filter_widget import CampaignFilterWidget

    widget = CampaignFilterWidget()
    widget._require_ceo.setChecked(False)
    widget._skip_this_chk.setChecked(False)
    widget.set_engine(_engine())
    widget.set_locked_wz(["N"], "primary")
    assert "4" in widget._wz_count.text() and "1" in widget._wz_count.text()
    widget.set_locked_wz([], "primary")
    assert widget._wz_count.text() == ""


def test_the_filter_row_says_when_the_assignment_is_broken(qapp):
    from ui.widgets.campaign_filter_widget import CampaignFilterWidget

    widget = CampaignFilterWidget()
    widget._require_ceo.setChecked(False)
    widget._skip_this_chk.setChecked(False)
    widget.set_engine(_engine())
    widget.set_locked_wz(["N"], "primary", "corrupt_file")
    filters = widget.get_filters()
    assert filters["wz_invalid"] is True and filters["filter_wz_codes"] == []
    assert "⚠" in widget._wz_chips.text()
    assert "5" in widget._wz_count.text()
    widget.set_locked_wz(["N"], "primary")
    assert widget.get_filters()["wz_invalid"] is False
    assert "⚠" not in widget._wz_chips.text()


def test_the_contact_forms_filter_has_no_wz_row(qapp):
    from ui.widgets.campaign_filter_widget import CampaignFilterWidget

    widget = CampaignFilterWidget(show_wz=False)
    widget.set_locked_wz(["N"], "any", "corrupt_file")
    filters = widget.get_filters()
    assert filters["filter_wz_codes"] == [] and filters["wz_invalid"] is False
    assert all(w.isHidden() for w in (widget._wz_label, widget._wz_chips,
                                       widget._wz_edit_btn, widget._wz_count))
    assert not CampaignFilterWidget()._wz_chips.isHidden()


def test_the_contact_forms_tab_builds_its_filter_without_the_wz_row():
    import inspect

    from ui.tabs import contact_forms_tab

    assert "CampaignFilterWidget(show_wz=False)" in inspect.getsource(contact_forms_tab)
