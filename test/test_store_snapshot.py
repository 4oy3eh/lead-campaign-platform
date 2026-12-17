"""Tests for the columnar-store disk snapshot and the batch ingest path.

Pure tests (no DB): npz roundtrip fidelity, format versioning, empty store,
add_rows == add_row parity, and the snapshot layer's fallback for backends
without a watermark. PG integration lives in test_sent_log.py.
"""
from __future__ import annotations

import random

import numpy as np
import pytest

from database.columnar_store import (
    CATEGORICAL_COLUMNS,
    CompanyColumnStore,
    StoreBuilder,
)


def _raw_rows(n: int = 500, seed: int = 3) -> list[tuple]:
    """Synthetic raw DB rows in the filter SELECT column order, with mess."""
    rng = random.Random(seed)
    cities = ["Berlin", "  Hamburg ", "münchen", "Köln", None, ""]
    industries = ["Handwerk", "IT & Software", None, "Bau  "]
    ceos = ["Max Muster", "unavailable", None, "  Erika Beispiel ", "unbekannt"]
    rows = []
    for i in range(1, n + 1):
        rows.append((
            i,
            rng.choice([f"info{i}@x.de", None, "", f" MAIL{i % 7}@X.DE "]),
            rng.choice([f"https://firma{i % 50}.de", None, ""]),
            rng.choice(ceos),
            rng.choice(["Herr", "Frau", None, ""]),
            rng.choice(["DE", "at", None]),
            rng.choice([f"1{i % 90:04d}", None, ""]),
            rng.choice(cities),
            rng.choice(industries),
            rng.choice([f"+49 30 {i % 100}", None]),
            rng.choice([f"Musterstr. {i % 30}", None, "  "]),
            rng.random() < 0.1,
            rng.choice(["osm", "manual", None]),
            rng.choice([
                f"Verband {i % 40} e.V. - Landesverband Bayern",
                f"Deutsche Gesellschaft für Thema{i % 60} e.V.",
                None,
                "",
            ]),
        ))
    return rows


def _rows_without_name(rows: list[tuple]) -> list[tuple]:
    """Drop the trailing name column, as a backend that predates it would."""
    return [r[:13] for r in rows]


def _build(rows, form_ready, batch: bool) -> CompanyColumnStore:
    builder = StoreBuilder()
    if batch:
        # Uneven chunks on purpose — exercises chunk boundaries.
        for start in range(0, len(rows), 137):
            builder.add_rows(rows[start:start + 137], form_ready)
    else:
        for row in rows:
            builder.add_row(row, form_ready)
    return builder.finalize()


def _assert_stores_equal(a: CompanyColumnStore, b: CompanyColumnStore) -> None:
    assert a.n == b.n
    np.testing.assert_array_equal(a.ids, b.ids)
    for name in ("junk", "has_form", "ceo_ok", "website_h", "email_h",
                 "phone_h", "ceo_h", "addr1_h", "addr2_h",
                 "org_dom_h", "org_mail_h", "org_name_h"):
        np.testing.assert_array_equal(
            getattr(a, name), getattr(b, name), err_msg=name
        )
    for cname in CATEGORICAL_COLUMNS:
        ca, cb = a.categoricals[cname], b.categoricals[cname]
        # Decoded per-row values must match (code numbering may differ).
        vals_a = [ca.uniques[c] for c in ca.codes]
        vals_b = [cb.uniques[c] for c in cb.codes]
        assert vals_a == vals_b, cname


class TestAddRowsParity:
    def test_batch_equals_per_row(self):
        rows = _raw_rows()
        form_ready = {r[0] for r in rows if r[0] % 11 == 0}
        _assert_stores_equal(
            _build(rows, form_ready, batch=False),
            _build(rows, form_ready, batch=True),
        )

    def test_batch_empty_chunk(self):
        builder = StoreBuilder()
        builder.add_rows([], set())
        assert builder.finalize().n == 0

    def test_rows_without_name_column(self):
        """A row tuple that predates the name column must still ingest.

        Both paths then yield no organisation-name key rather than raising,
        so a backend that has not been updated degrades instead of breaking.
        """
        rows = _rows_without_name(_raw_rows(60))
        per_row = _build(rows, set(), batch=False)
        batched = _build(rows, set(), batch=True)
        _assert_stores_equal(per_row, batched)
        assert not per_row.org_name_h.any()
        # Domain/mail keys come from other columns and are unaffected.
        assert per_row.org_dom_h.any()


class TestOrganisationDedupKind:
    def test_entries_cover_all_three_key_columns(self):
        store = _build(_raw_rows(300), set(), batch=True)
        keys, rows = store.dedup_entries("organisation")
        assert keys.size == rows.size
        assert (keys != 0).all()
        assert np.all(np.diff(keys) >= 0)
        # Every emitted key must be the one its row holds in some org column.
        assert np.all(
            (keys == store.org_dom_h[rows])
            | (keys == store.org_mail_h[rows])
            | (keys == store.org_name_h[rows])
        )

    def test_branches_share_a_key_distinct_societies_do_not(self):
        store = _build(_raw_rows(300), set(), batch=True)
        # "… Landesverband Bayern" rows collapse onto one core; the
        # "Deutsche Gesellschaft für ThemaN" rows must not collapse together.
        assert np.unique(store.org_name_h[store.org_name_h != 0]).size > 1


class TestSnapshotRoundtrip:
    def test_roundtrip_identical(self, tmp_path):
        rows = _raw_rows()
        store = _build(rows, {1, 2, 3}, batch=True)
        store.warm_dedup_orders()
        path = tmp_path / "store.npz"
        store.save_npz(path)

        loaded = CompanyColumnStore.load_npz(path)
        _assert_stores_equal(store, loaded)
        # Dedup grouping must survive the roundtrip (hashes byte-identical).
        for kind in CompanyColumnStore.DEDUP_KINDS:
            ka, ra = store.dedup_entries(kind)
            kb, rb = loaded.dedup_entries(kind)
            np.testing.assert_array_equal(ka, kb)
            np.testing.assert_array_equal(ra, rb)

    def test_roundtrip_empty_store(self, tmp_path):
        store = CompanyColumnStore.empty()
        path = tmp_path / "empty.npz"
        store.save_npz(path)
        assert CompanyColumnStore.load_npz(path).n == 0

    def test_version_mismatch_rejected(self, tmp_path):
        import json

        store = _build(_raw_rows(50), set(), batch=True)
        path = tmp_path / "store.npz"
        store.save_npz(path)

        # Corrupt the embedded meta version.
        data = dict(np.load(path))
        meta = json.loads(bytes(data["meta_json"]).decode())
        meta["version"] = -1
        data["meta_json"] = np.frombuffer(
            json.dumps(meta).encode(), dtype=np.uint8
        )
        with open(path, "wb") as fh:
            np.savez(fh, **data)
        with pytest.raises(ValueError, match="version"):
            CompanyColumnStore.load_npz(path)


class TestSnapshotLayerFallback:
    def test_no_watermark_backend_builds_plain(self, tmp_path):
        """A database without connection settings (fakes) skips snapshots."""
        from database.store_snapshot import load_or_build_store
        from test.test_filter_engine_parity import FakeDB, _make_records

        db = FakeDB(_make_records(1), {}, {})
        store = load_or_build_store(db, tmp_path)
        assert store.n > 0
        assert not list(tmp_path.iterdir())  # nothing cached

    def test_engine_results_equal_after_snapshot(self, tmp_path):
        """FilterEngine on snapshot-loaded store == engine on fresh store."""
        from database.filter_engine import EngineParams, FilterEngine, FilterContext
        import numpy as np_

        rows = _raw_rows(300, seed=9)
        store = _build(rows, set(), batch=True)
        path = tmp_path / "s.npz"
        store.save_npz(path)
        loaded = CompanyColumnStore.load_npz(path)

        def _engine(s):
            e = FilterEngine()
            e._ctx = FilterContext(
                store=s, sent_this={}, sent_all={},
                sent_this_ts=np_.full(s.n, np_.nan),
                sent_all_ts=np_.full(s.n, np_.nan),
            )
            e._loaded = True
            return e

        params = EngineParams(campaign_type="email", require_ceo=True,
                              filter_countries=["DE"])
        e1, e2 = _engine(store), _engine(loaded)
        e1.recompute_all(params)
        e2.recompute_all(params)
        assert e1.count() == e2.count()
        assert e1.get_included() == e2.get_included()
