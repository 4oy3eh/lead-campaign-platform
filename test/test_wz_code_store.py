"""WZCodeStore: building, alignment, per-node counts and the disk cache.

No database: rows are fed to the builder the way ``load_wz_code_store``
streams them, ``(company_id, junk, website, c1, c2, c3, c4)``.
"""
from __future__ import annotations

import numpy as np
import pytest

from database.wz.code_store import (
    NO_CODE,
    WZCodeStore,
    WZCodeStoreBuilder,
    WZNodeIndex,
    count_by_node,
    load_or_build_wz_store,
    read_cached_wz_store,
)

INDEX = WZNodeIndex.default()


def _store(rows) -> WZCodeStore:
    builder = WZCodeStoreBuilder(INDEX)
    builder.add_rows(rows)
    return builder.finalize()


class _MainStore:
    """The parts of a CompanyColumnStore the WZ store reads."""

    def __init__(self, ids, website_h=None, junk=None):
        self.ids = np.asarray(ids, dtype=np.int64)
        self.n = len(ids)
        self.website_h = np.asarray(website_h if website_h is not None else [1] * self.n,
                                    dtype=np.int64)
        self.junk = np.asarray(junk if junk is not None else [False] * self.n, dtype=bool)


ROWS = [
    # id, junk, website, primary, s1, s2, s3
    (5, False, "a.de", "70.20.0", "62.10.1", None, None),
    (2, False, "a.de", "70.20.0", "62.10.1", None, None),   # shares a.de
    (9, False, "b.de", "62.10.1", "70.20.0", "70.10.1", None),
    (7, False, "c.de", None, None, None, None),               # refused
    (8, True, "junk.de", "70.20.0", None, None, None),        # junk
    (11, False, "d.de", "99.99.9", None, None, None),          # unknown code
]


def _at(counts_array, code):
    return int(counts_array[INDEX.index[code]])


def test_ancestor_table_and_sentinel_row():
    pos = INDEX.index["70.20.0"]
    assert [INDEX.codes[i] for i in INDEX.ancestors[pos]] == ["N", "70", "70.2", "70.20",
                                                              "70.20.0"]
    assert (INDEX.ancestors[NO_CODE] == NO_CODE).all()


def test_covered_mask_takes_subtrees_and_never_the_no_code_slot():
    mask = INDEX.covered_mask(["70.2", "Z"])
    assert mask[INDEX.index["70.20.0"]] and mask[INDEX.index["70.2"]]
    assert not mask[INDEX.index["70"]] and not mask[NO_CODE]


def test_builder_sorts_by_id_and_marks_refusals_and_unknown_codes():
    builder = WZCodeStoreBuilder(INDEX)
    builder.add_rows(ROWS)
    store = builder.finalize()
    assert store.ids.tolist() == [2, 5, 7, 8, 9, 11]
    assert store.refused.tolist() == [False, False, True, False, False, True]
    assert builder.unknown_codes == 1
    assert store.junk.tolist() == [False, False, False, True, False, False]


def test_alignment_fills_missing_rows_with_not_analysed():
    store = _store(ROWS)
    aligned = store.aligned_to(_MainStore([1, 2, 7, 9, 50]))
    assert aligned.analysed.tolist() == [False, True, True, True, False]
    assert aligned.codes[0].tolist() == [NO_CODE] * 4
    assert INDEX.codes[aligned.codes[1, 0]] == "70.20.0"
    assert aligned.codes[2, 0] == NO_CODE  # refused


def test_primary_counts_are_additive_up_the_tree():
    counts = count_by_node(_store(ROWS), INDEX)
    assert _at(counts.primary, "70.20.0") == 2       # ids 2 and 5; junk 8 left out
    assert _at(counts.primary, "N") == 2
    assert _at(counts.primary, "K") == 1             # 62.10.1 is in K
    total_sections = sum(_at(counts.primary, c) for c in ("N", "K"))
    assert total_sections == counts.coded == 3


def test_any_counts_each_company_once_per_node():
    counts = count_by_node(_store(ROWS), INDEX)
    # id 9 has 70.20.0 and 70.10.1: both under 70, counted once there.
    assert _at(counts.any, "70") == 3
    assert _at(counts.any, "70.20.0") == 3
    assert _at(counts.any, "70.10.1") == 1
    assert _at(counts.any, "N") == 3


def test_a_shared_site_counts_once_as_website():
    counts = count_by_node(_store(ROWS), INDEX)
    assert _at(counts.sites_primary, "70.20.0") == 1
    assert _at(counts.primary, "70.20.0") == 2
    assert counts.sites == 4                          # a, b, c, d (junk left out)
    assert (counts.companies, counts.coded, counts.refused) == (5, 3, 2)


def test_not_analysed_counts_non_junk_companies_with_a_website():
    main = _MainStore([2, 5, 9, 20, 21, 22], website_h=[1, 1, 1, 3, 0, 4],
                      junk=[False, False, False, False, False, True])
    counts = count_by_node(_store(ROWS), INDEX, main_store=main)
    assert counts.not_analysed == 1                   # 20 (21 has no site, 22 is junk)


def test_npz_round_trip(tmp_path):
    store = _store(ROWS)
    store.save_npz(tmp_path / "x.npz")
    again = WZCodeStore.load_npz(tmp_path / "x.npz")
    for name in ("ids", "junk", "site_h", "codes"):
        assert np.array_equal(getattr(store, name), getattr(again, name))
    assert again.catalog_key == INDEX.catalog_key


@pytest.fixture(autouse=True)
def _fakes_are_their_own_store(monkeypatch):
    """The fake databases here implement the ``WzStore`` methods themselves."""
    from database.wz import code_store

    for module in (code_store,):
        monkeypatch.setattr(module, "WzStore", lambda db: db)


class _FakeDB:
    config = {"host": "h", "port": 1, "dbname": "d", "user": "u"}

    def __init__(self, rows):
        self.rows = rows
        self.fingerprint = ("1",)
        self.reads = 0

    def get_wz_fingerprint(self):
        return self.fingerprint

    def load_wz_code_store(self):
        self.reads += 1
        return _store(self.rows)


def test_the_disk_cache_hits_and_a_changed_fingerprint_rebuilds(tmp_path):
    db = _FakeDB(ROWS)
    first = load_or_build_wz_store(db, tmp_path)
    assert db.reads == 1
    again = load_or_build_wz_store(db, tmp_path)
    assert db.reads == 1 and np.array_equal(first.ids, again.ids)

    db.fingerprint = ("2",)
    db.rows = ROWS[:2]
    stale: list[WZCodeStore] = []
    fresh = load_or_build_wz_store(db, tmp_path, on_stale=stale.append)
    assert db.reads == 2 and fresh.n == 2
    assert len(stale) == 1 and stale[0].n == len(ROWS)
    assert read_cached_wz_store(tmp_path, "other-db") is None


def test_a_db_error_propagates(tmp_path):
    db = _FakeDB(ROWS)

    def boom():
        raise RuntimeError("down")

    db.load_wz_code_store = boom
    with pytest.raises(RuntimeError):
        load_or_build_wz_store(db, tmp_path)
