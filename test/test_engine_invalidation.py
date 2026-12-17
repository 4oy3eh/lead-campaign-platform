"""Tests for FilterEngine selective sent-history invalidation.

The sent history is read off the GUI thread (``read_sent_history()``, which
leaves the engine unchanged) and applied on it (``apply_sent_history()``).
The apply must drop ONLY the rule masks that read sent timestamps and keep
company-data masks cached, while producing results identical to a freshly
loaded engine at every observable output. A result read for an older company
snapshot (reloaded meanwhile, for new data or another profile) is not applied.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta

from database.dedup_settings import DeduplicationSettings
from database.filter_engine import (
    _SENT_DEPENDENT_RULES,
    EngineParams,
    FilterEngine,
)
from test.test_filter_engine_parity import FakeDB, _make_records, _make_sent

COMPANY_DATA_RULES = ("base_email", "require_ceo", "geo", "same_website")


def _full_params() -> EngineParams:
    """Params that activate every rule family at once."""
    return EngineParams(
        campaign_type="email",
        profile_id="profile-x",
        require_ceo=True,
        exclude_contacted_months=3,
        exclude_contacted_any_months=6,
        filter_countries=["DE"],
        filter_city_tags=["%a%"],
        dedup=DeduplicationSettings(
            same_website=True,
            same_email_months=0,
            same_ceo_months=2,
            same_phone=True,
            same_address_weeks=4,
        ),
        reserved_ids=frozenset(),
    )


def _snapshot(engine: FilterEngine, params: EngineParams) -> dict:
    out = {
        "count": engine.count(),
        "included": engine.get_included(),
    }
    from database.filter_engine import _active_rule_names

    for name in _active_rule_names(params):
        out[f"marginal:{name}"] = engine.marginal(name)
        out[f"raw:{name}"] = engine.raw_excluded(name)
    return out


def _build(seed: int = 7):
    records = _make_records(seed)
    ids = sorted(records)
    rng = random.Random(seed + 1)
    sent_this = _make_sent(rng, ids, 0.15)
    sent_all = {**_make_sent(rng, ids, 0.25), **sent_this}
    db = FakeDB(records, sent_this, sent_all)
    engine = FilterEngine()
    engine.load(db, "profile-x")
    assert engine.is_loaded
    return db, engine, ids


class TestSelectiveReload:
    def test_reload_matches_fresh_engine(self):
        db, engine, ids = _build()
        params = _full_params()
        engine.recompute_all(params)
        _snapshot(engine, params)  # warm all caches

        # Mutate sent history: new campaign sent to 50 more companies,
        # one old entry disappears (e.g. test-campaign undo).
        rng = random.Random(99)
        now = datetime.now()
        for cid in rng.sample(ids, 50):
            db._sent_this[cid] = now
            db._sent_all[cid] = now
        removed = next(iter(db._sent_all))
        db._sent_all.pop(removed, None)
        db._sent_this.pop(removed, None)

        assert engine.apply_sent_history(engine.read_sent_history(db))
        engine.recompute_all(params)
        reloaded = _snapshot(engine, params)

        fresh = FilterEngine()
        fresh.load(db, "profile-x")
        fresh.recompute_all(params)
        assert reloaded == _snapshot(fresh, params)

    def test_reload_keeps_company_rule_masks(self):
        db, engine, _ = _build()
        params = _full_params()
        engine.recompute_all(params)

        kept_before = {name: engine._cache[name] for name in COMPANY_DATA_RULES}
        assert engine.apply_sent_history(engine.read_sent_history(db))

        for name in _SENT_DEPENDENT_RULES:
            assert name not in engine._cache
            assert name not in engine._hash_cache
        for name in COMPANY_DATA_RULES:
            assert engine._cache[name] is kept_before[name]  # same array object

        # After recompute the kept masks are reused, not rebuilt.
        engine.recompute_all(params)
        for name in COMPANY_DATA_RULES:
            assert engine._cache[name] is kept_before[name]

    def test_public_invalidate(self):
        db, engine, _ = _build()
        params = _full_params()
        engine.recompute_all(params)
        before = _snapshot(engine, params)

        engine.invalidate()
        assert engine._cache == {} and engine._hash_cache == {}
        engine.recompute_all(params)
        assert _snapshot(engine, params) == before

    def test_reserved_ids_hash_no_sort_dependency(self):
        """Same frozenset content → cache hit regardless of construction order."""
        from database.filter_engine import _rule_params_hash

        a = EngineParams(reserved_ids=frozenset([3, 1, 2]))
        b = EngineParams(reserved_ids=frozenset([2, 3, 1]))
        assert _rule_params_hash("reserved_ids", a) == _rule_params_hash(
            "reserved_ids", b
        )
        c = EngineParams(reserved_ids=frozenset([1, 2]))
        assert _rule_params_hash("reserved_ids", a) != _rule_params_hash(
            "reserved_ids", c
        )

    def test_reload_after_time_passage_semantics(self):
        """Cutoff-based rules read fresh timestamps after reload."""
        db, engine, ids = _build()
        params = EngineParams(
            campaign_type="email",
            profile_id="profile-x",
            require_ceo=False,
            exclude_contacted_months=1,
            exclude_contacted_any_months=None,
        )
        engine.recompute_all(params)
        base_count = engine.count()

        # Everyone contacted yesterday → skip_this should exclude far more.
        yesterday = datetime.now() - timedelta(days=1)
        for cid in ids:
            db._sent_this[cid] = yesterday
        assert engine.apply_sent_history(engine.read_sent_history(db))
        engine.recompute_all(params)
        assert engine.count() < base_count
        assert engine.count() == 0 or engine.marginal("skip_this") >= 0


class TestReadThenApply:
    def test_the_read_leaves_the_engine_unchanged(self):
        db, engine, ids = _build()
        params = _full_params()
        engine.recompute_all(params)
        before = _snapshot(engine, params)
        cache = dict(engine._cache)
        sent_this = engine._ctx.sent_this

        db._sent_this[ids[0]] = datetime.now()
        history = engine.read_sent_history(db)

        assert history is not None and ids[0] in history.sent_this
        assert engine._ctx.sent_this is sent_this
        assert engine._cache == cache
        engine.recompute_all(params)
        assert _snapshot(engine, params) == before

    def test_a_result_for_an_older_snapshot_is_not_applied(self):
        """The engine reloaded its companies meanwhile: the rows no longer match."""
        db, engine, ids = _build()
        history = engine.read_sent_history(db)
        engine.load(db, "profile-x")
        sent_this = engine._ctx.sent_this

        assert engine.apply_sent_history(history) is False
        assert engine._ctx.sent_this is sent_this

    def test_a_result_for_the_profile_before_a_switch_is_not_applied(self):
        """A profile switch reloads the engine; the old profile's read is stale."""
        db, engine, _ = _build()
        history = engine.read_sent_history(db)
        engine.load(db, "profile-y")

        assert history.snapshot.profile_id == "profile-x"
        assert engine.apply_sent_history(history) is False

    def test_nothing_to_read_before_the_first_load(self):
        db, _, _ = _build()
        engine = FilterEngine()
        assert engine.read_sent_history(db) is None
        assert engine.apply_sent_history(None) is False


class TestBuildThenInstall:
    """The loader thread builds a snapshot; the GUI thread installs it."""

    def test_building_leaves_the_engine_unchanged(self):
        db, engine, _ = _build()
        ctx = engine._ctx

        built = engine.build_context(db, "profile-y")

        assert engine._ctx is ctx
        assert built.profile_id == "profile-y"

    def test_installing_replaces_the_snapshot_and_drops_every_mask(self):
        db, engine, _ = _build()
        engine.recompute_all(_full_params())

        engine.install(engine.build_context(db, "profile-x"))

        assert engine.is_loaded and engine._cache == {} and engine._hash_cache == {}

    def test_installing_nothing_marks_the_engine_unloaded(self):
        _, engine, _ = _build()
        engine.install(None)
        assert not engine.is_loaded
