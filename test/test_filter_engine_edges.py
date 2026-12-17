"""Edges of database.filter_engine that mutation testing found unchecked.

See docs/mutation_2026-12.md. A handful of synthetic companies (``.example``)
in memory; no database.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from database import filter_engine as fe
from database.columnar_store import CompanyColumnStore, dt_to_epoch
from database.dedup_settings import DeduplicationSettings
from database.filter_engine import CompanyRecord, EngineParams, FilterEngine

NOW = datetime.now()


def _record(company_id: int, **fields) -> CompanyRecord:
    """Companies 1 and 2 share every key; 3 to 5 share nothing."""
    shared = company_id in (1, 2)
    key = "one" if shared else f"n{company_id}"
    values = dict(
        id=company_id, email=f"info@{key}.example", website=f"https://{key}.example",
        ceo_name="Anna Schmidt" if shared else f"Chef {company_id}", ceo_gender="Frau",
        country="DE", plz="10115", city="Berlin", industry="Beratung",
        industry_ai_category="", industry_ai_subcategory="",
        phone="+49 30 1000" if shared else f"+49 30 {2000 + company_id}",
        address_key=f"10115|berlin|weg {key}", source="test", junk=False,
        has_form_ready=company_id == 2, name=f"Firma {key}",
    )
    values.update(fields)
    return CompanyRecord(**values)


class _DB:
    """The ``db.filter_data`` repository over in-memory companies."""

    def __init__(self, records, sent_this=None, sent_all=None):
        self.records = {r.id: r for r in records}
        self.sent_this = sent_this or {}
        self.sent_all = sent_all or {}
        self.profiles_asked: list = []

    @property
    def filter_data(self):
        return self

    def load_filter_data(self):
        return dict(self.records)

    def load_filter_data_columnar(self):
        return CompanyColumnStore.from_records(self.load_filter_data())

    def load_sent_history(self, profile_id):
        self.profiles_asked.append(profile_id)
        return dict(self.sent_this)

    def load_sent_history_all_profiles(self):
        return dict(self.sent_all)


def _engine(records=None, **db_kwargs) -> FilterEngine:
    engine = FilterEngine()
    engine.load(_DB(records or [_record(i) for i in range(1, 6)], **db_kwargs), "p1")
    return engine


def _params(**fields) -> EngineParams:
    base = dict(campaign_type="email", profile_id="p1", require_ceo=False,
                exclude_contacted_months=None)
    base.update(fields)
    return EngineParams(**base)


def _included(engine: FilterEngine, params: EngineParams) -> list[int]:
    engine.recompute_all(params)
    return engine.get_included()


# ============================================================================
# The filter widget's dict
# ============================================================================


def test_every_widget_field_reaches_the_engine():
    dedup = DeduplicationSettings(same_email_months=3)
    filters = {
        "require_ceo": False, "require_website": False,
        "exclude_contacted_months": 6, "exclude_contacted_any_months": 12,
        "filter_countries": ["DE"], "filter_plz_list": ["10115"],
        "filter_city_tags": ["%Berlin%"], "filter_industry_tags": ["%Bau%"],
        "filter_industry_exclude_tags": ["%Handel%"], "filter_source_tags": ["osm"],
        "dedup": dedup, "manual_excluded_ids": [7, 8],
        "filter_wz_codes": ["62"], "wz_match": "any", "wz_invalid": True,
    }
    assert EngineParams.from_filter_widget(filters, "forms", "p9") == EngineParams(
        campaign_type="forms", profile_id="p9", require_ceo=False, require_website=False,
        exclude_contacted_months=6, exclude_contacted_any_months=12,
        filter_countries=["DE"], filter_plz_list=["10115"], filter_city_tags=["%Berlin%"],
        filter_industry_tags=["%Bau%"], filter_industry_exclude_tags=["%Handel%"],
        filter_source_tags=["osm"], dedup=dedup, manual_excluded_ids=frozenset({7, 8}),
        filter_wz_codes=["62"], wz_match="any", wz_invalid=True,
    )


def test_an_empty_widget_dict_gives_the_safe_defaults():
    """A CEO and a website are required, and anyone this profile mailed is skipped."""
    params = EngineParams.from_filter_widget({}, "email", "p1")
    assert params == EngineParams(campaign_type="email", profile_id="p1")
    assert (params.require_ceo, params.require_website, params.exclude_contacted_months,
            params.wz_match) == (True, True, 0, "primary")


# ============================================================================
# Cache keys: a change a rule reads must reach its cache key
# ============================================================================

_DEDUP_OFF = _params(dedup=None)

_KEY_CHANGES = [
    ("require_ceo", _params(require_ceo=True), _params(require_ceo=False)),
    ("same_website", _DEDUP_OFF, _params(dedup=DeduplicationSettings(same_website=True))),
    ("same_website", _params(dedup=DeduplicationSettings()),
     _params(dedup=DeduplicationSettings(), campaign_type="forms")),
    ("same_organisation", _DEDUP_OFF,
     _params(dedup=DeduplicationSettings(same_organisation=True))),
    ("same_email", _DEDUP_OFF, _params(dedup=DeduplicationSettings(same_email_months=0))),
    ("same_ceo", _DEDUP_OFF, _params(dedup=DeduplicationSettings(same_ceo_months=2))),
    ("same_ceo", _params(dedup=DeduplicationSettings(same_ceo_months=2)),
     _params(dedup=DeduplicationSettings(same_ceo_months=3))),
    ("same_phone", _DEDUP_OFF, _params(dedup=DeduplicationSettings(same_phone=True))),
    ("same_address", _DEDUP_OFF,
     _params(dedup=DeduplicationSettings(same_address_weeks=4))),
    ("same_address", _params(dedup=DeduplicationSettings(same_address_weeks=4)),
     _params(dedup=DeduplicationSettings(same_address_weeks=5))),
    ("manual_excluded", _params(), _params(manual_excluded_ids=frozenset({1}))),
    ("wz_codes", _params(), _params(filter_wz_codes=["62"])),
    ("wz_codes", _params(filter_wz_codes=["62"]),
     _params(filter_wz_codes=["62"], wz_match="any")),
    ("wz_codes", _params(), _params(wz_invalid=True)),
]


@pytest.mark.parametrize("rule, before, after", _KEY_CHANGES,
                         ids=[f"{rule}-{i}" for i, (rule, _b, _a) in enumerate(_KEY_CHANGES)])
def test_a_change_the_rule_reads_changes_its_cache_key(rule, before, after):
    assert fe._rule_params_hash(rule, before) != fe._rule_params_hash(rule, after)


def test_every_active_rule_is_named():
    params = _params(
        require_ceo=True, exclude_contacted_months=0, exclude_contacted_any_months=0,
        filter_countries=["DE"], filter_industry_exclude_tags=["%x%"],
        dedup=DeduplicationSettings(same_email_months=0, same_ceo_months=0,
                                    same_phone=True, same_address_weeks=0),
        reserved_ids=frozenset({1}), manual_excluded_ids=frozenset({2}),
        filter_wz_codes=["62"],
    )
    assert fe._active_rule_names(params) == [
        "base_email", "require_ceo", "skip_this", "skip_any", "geo", "industry_exclude",
        "same_website", "same_organisation", "same_email", "same_ceo", "same_phone",
        "same_address", "reserved_ids", "manual_excluded", "wz_codes",
    ]


# ============================================================================
# Each rule, switched off, excludes nobody
# ============================================================================

_NO_DEDUP = DeduplicationSettings(same_website=False, same_organisation=False)

_SWITCHED_OFF = [
    (fe.RequireCEORule, _params(require_ceo=False)),
    (fe.SkipThisProfileRule, _params(exclude_contacted_months=None)),
    (fe.SkipAnyProfileRule, _params(exclude_contacted_any_months=None)),
    (fe.IndustryExcludeRule, _params()),
    (fe.SameWebsiteDedup, _params(dedup=None)),
    (fe.SameWebsiteDedup, _params(dedup=_NO_DEDUP)),
    (fe.SameOrganisationDedup, _params(dedup=None)),
    (fe.SameOrganisationDedup, _params(dedup=_NO_DEDUP)),
    (fe.SameEmailDedup, _params(dedup=None)),
    (fe.SameEmailDedup, _params(dedup=_NO_DEDUP)),
    (fe.SameCEODedup, _params(dedup=None)),
    (fe.SameCEODedup, _params(dedup=_NO_DEDUP)),
    (fe.SamePhoneDedup, _params(dedup=None)),
    (fe.SamePhoneDedup, _params(dedup=_NO_DEDUP)),
    (fe.SameAddressDedup, _params(dedup=None)),
    (fe.SameAddressDedup, _params(dedup=_NO_DEDUP)),
    (fe.ReservedIDsRule, _params()),
]


@pytest.mark.parametrize("rule, params", _SWITCHED_OFF,
                         ids=[f"{r.__name__}-{i}" for i, (r, _p) in enumerate(_SWITCHED_OFF)])
def test_a_switched_off_rule_excludes_nobody(rule, params):
    sent = {1: NOW, 2: NOW}
    engine = _engine([_record(i, ceo_gender="") for i in range(1, 6)],
                     sent_this=sent, sent_all=sent)
    mask = rule().compute(engine._ctx, params)
    assert mask.dtype == np.bool_
    assert mask.shape == (5,)
    assert not mask.any()


# ============================================================================
# Dedup details
# ============================================================================


def _sent_engine(sent_at: datetime) -> FilterEngine:
    sent = {1: sent_at}
    return _engine(sent_this=sent, sent_all=sent)


@pytest.mark.parametrize("rule, dedup", [
    ("same_ceo", DeduplicationSettings(same_website=False, same_organisation=False,
                                       same_ceo_months=2)),
    ("same_address", DeduplicationSettings(same_website=False, same_organisation=False,
                                           same_address_weeks=4)),
])
def test_a_contact_before_the_window_does_not_count(rule, dedup):
    engine = _sent_engine(NOW - timedelta(days=200))
    engine.recompute_all(_params(dedup=dedup))
    assert engine.raw_excluded(rule) == 1  # only the loser of the pair


@pytest.mark.parametrize("rule, dedup", [
    ("same_ceo", DeduplicationSettings(same_website=False, same_organisation=False,
                                       same_ceo_months=2)),
    ("same_address", DeduplicationSettings(same_website=False, same_organisation=False,
                                           same_address_weeks=4)),
])
def test_a_contact_exactly_at_the_cutoff_counts(rule, dedup, monkeypatch):
    sent_at = NOW - timedelta(days=10)
    monkeypatch.setattr(fe, "_cutoff_epoch", lambda **kw: dt_to_epoch(sent_at))
    engine = _sent_engine(sent_at)
    engine.recompute_all(_params(dedup=dedup))
    assert engine.raw_excluded(rule) == 2  # the whole pair


@pytest.mark.parametrize("dedup", [
    DeduplicationSettings(same_website=False, same_organisation=False, same_ceo_months=0),
    DeduplicationSettings(same_website=False, same_organisation=False, same_address_weeks=0),
], ids=["same_ceo", "same_address"])
def test_a_pair_keeps_the_member_no_other_rule_drops(dedup):
    """1 has no e-mail; the pair keeps 2 instead of losing both."""
    engine = _engine([_record(1, email="")] + [_record(i) for i in range(2, 6)])
    assert _included(engine, _params(dedup=dedup)) == [2, 3, 4, 5]


def test_a_forms_campaign_keeps_the_organisation_member_with_a_form():
    engine = _engine()
    dedup = DeduplicationSettings(same_website=False, same_organisation=True)
    mask = fe.SameOrganisationDedup().compute(engine._ctx,
                                             _params(campaign_type="forms", dedup=dedup))
    assert mask.tolist() == [True, False, False, False, False]


def test_a_group_without_priorities_keeps_its_first_row():
    keys = np.array([5, 5, 9], dtype=np.int64)
    rows = np.array([0, 1, 2], dtype=np.int64)
    assert fe._dedup_masks(keys, rows, None, None, 3).tolist() == [False, True, False]


def test_cutoffs_in_weeks():
    assert fe._cutoff(weeks=0) == datetime.min
    four_weeks = fe._cutoff(weeks=4)
    assert abs((datetime.now() - timedelta(weeks=4)) - four_weeks) < timedelta(seconds=5)
    assert fe._cutoff_epoch(weeks=4) == pytest.approx(dt_to_epoch(four_weeks), abs=5)
    assert fe._cutoff_epoch(months=0) == float("-inf")


# ============================================================================
# The engine's own state
# ============================================================================


def test_a_new_engine_has_nothing_to_count():
    engine = FilterEngine()
    assert engine.is_loaded is False
    assert (engine.count(), engine.get_included(), engine.marginal("geo")) == (0, [], 0)


def test_a_failed_load_leaves_the_engine_unloaded():
    engine = _engine()
    engine.install(None)
    assert engine.is_loaded is False


def test_a_reload_drops_the_old_rule_results():
    engine = _engine()
    _included(engine, _params(manual_excluded_ids=frozenset({1})))
    engine.install(engine.build_context(_DB([_record(i) for i in range(1, 6)]), "p1"))
    assert (engine.count(), engine.raw_excluded("manual_excluded")) == (5, None)


def test_the_sent_history_is_read_for_the_loaded_profile():
    db = _DB([_record(i) for i in range(1, 6)])
    engine = FilterEngine()
    engine.load(db, "p7")
    engine.read_sent_history(db)
    assert db.profiles_asked == ["p7", "p7"]


def test_an_applied_sent_history_is_what_the_rules_read():
    db = _DB([_record(i) for i in range(1, 6)])
    engine = FilterEngine()
    engine.load(db, "p1")
    params = _params(exclude_contacted_months=0, exclude_contacted_any_months=0)
    assert _included(engine, params) == [1, 2, 3, 4, 5]
    db.sent_this, db.sent_all = {1: NOW}, {2: NOW}
    assert engine.apply_sent_history(engine.read_sent_history(db)) is True
    assert engine.count() == 5 - 0  # nothing recomputed yet: the masks were dropped
    assert _included(engine, params) == [3, 4, 5]


class _Cache:
    """An AppDataCache stand-in that serves its own data and says what it was asked."""

    def __init__(self, records, sent_this, sent_all):
        self.records = {r.id: r for r in records}
        self.sent_this, self.sent_all = sent_this, sent_all
        self.asked: list = []

    def get_company_store(self, db):
        self.asked.append(("store", db))
        return CompanyColumnStore.from_records(dict(self.records))

    def get_sent_history(self, db, profile_id):
        self.asked.append(("this", db, profile_id))
        return dict(self.sent_this)

    def get_sent_history_all_profiles(self, db):
        self.asked.append(("all", db))
        return dict(self.sent_all)


def test_the_data_cache_serves_the_load_and_the_sent_history():
    cache = _Cache([_record(i) for i in range(1, 4)], {1: NOW}, {2: NOW})
    engine = FilterEngine()
    engine.set_data_cache(cache)
    engine.load("db", "p3")
    params = _params(exclude_contacted_months=0, exclude_contacted_any_months=0)
    assert engine.total_companies == 3
    assert _included(engine, params) == [3]
    engine.read_sent_history("db")
    assert cache.asked == [("store", "db"), ("this", "db", "p3"), ("all", "db"),
                           ("this", "db", "p3"), ("all", "db")]


class _RecordsCache:
    """An older cache: companies as records, no ``get_company_store`` at all."""

    def __init__(self, records):
        self.records = {r.id: r for r in records}
        self.asked: list = []

    def get_companies(self, db):
        self.asked.append(db)
        return dict(self.records)

    def get_sent_history(self, db, profile_id):
        return {}

    def get_sent_history_all_profiles(self, db):
        return {}


def test_a_cache_without_a_column_store_is_read_as_records():
    cache = _RecordsCache([_record(i) for i in range(1, 4)])
    engine = FilterEngine(data_cache=cache)
    engine.load("db", "p1")
    assert engine.total_companies == 3
    assert cache.asked == ["db"]


def test_a_load_that_fails_leaves_the_engine_unloaded_without_raising():
    class Broken(_DB):
        def load_filter_data_columnar(self):
            raise OSError("connection closed")

    engine = FilterEngine()
    engine.load(Broken([]), "p1")
    assert engine.is_loaded is False


def test_a_rule_that_fails_excludes_nobody(monkeypatch):
    engine = _engine()

    def broken(ctx, params):
        raise RuntimeError("broken rule")

    monkeypatch.setattr(fe._RULE_MAP["manual_excluded"], "compute", broken)
    assert _included(engine, _params(manual_excluded_ids=frozenset({1}))) == [1, 2, 3, 4, 5]
    assert engine.raw_excluded("manual_excluded") == 0


def test_masks_dropped_after_the_recompute_count_as_nothing():
    engine = _engine()
    _included(engine, _params(manual_excluded_ids=frozenset({1})))
    engine.invalidate()
    assert engine.marginal("manual_excluded") == 0
    assert engine.raw_excluded("manual_excluded") == 0


def test_a_mask_removed_from_outside_is_noticed():
    engine = _engine()
    _included(engine, _params(manual_excluded_ids=frozenset({1})))
    assert engine.count() == 4
    engine._cache.pop("manual_excluded")  # what a data refresh in the main window does
    assert engine.count() == 5


def test_an_unknown_id_is_not_counted_as_included():
    engine = _engine()
    engine.recompute_all(_params())
    assert engine.count_included([999]) == 0
    assert FilterEngine().count_included([1]) == 0


def test_a_rule_without_its_mask_does_not_hide_the_next_rules():
    engine = _engine([_record(1, email="")] + [_record(i) for i in range(2, 6)])
    engine.recompute_all(_params(manual_excluded_ids=frozenset({1})))
    engine._cache.pop("base_email")
    assert engine.excluding_rules([1]) == {1: ["manual_excluded"]}


def test_the_rules_that_exclude_each_company_are_named():
    engine = _engine([_record(1, email="")] + [_record(i) for i in range(2, 6)])
    engine.recompute_all(_params(manual_excluded_ids=frozenset({1, 3})))
    assert engine.excluding_rules([1, 3, 4, 999]) == {
        1: ["base_email", "manual_excluded"], 3: ["manual_excluded"], 4: []}
    assert engine.excluding_rules([999]) == {}
    assert FilterEngine().excluding_rules([1]) == {}


def test_known_ids_are_the_ones_in_the_snapshot():
    engine = _engine()
    assert engine.known_ids([1, 5, 999]) == {1, 5}
    assert engine.known_ids([999]) == set()
    assert FilterEngine().known_ids([1]) == set()

