"""Columnar snapshot of every company's current WZ 2025 codes.

One streaming SQL query (``WzStore.load_wz_code_store``) reads, for
each company whose website has a current verdict, up to four codes (primary
plus three secondary) or a refusal. This module keeps them as numpy arrays,
serves two consumers from the same data, and caches them on disk:

* the WZ tab's tree counts (:func:`count_by_node`), and
* the campaign filter's ``wz_codes`` rule, through :meth:`WZCodeStore.aligned_to`,
  which lines the codes up with the rows of the main
  :class:`~database.columnar_store.CompanyColumnStore`.

So the number shown at a tree node is the number the filter can select.

Codes are stored as int16 indexes into :class:`WZNodeIndex` (the catalog's
2,030 nodes in catalog order); ``-1`` means "no code". Index ``-1`` of the
ancestor table and of a coverage mask is a sentinel slot, so ``table[codes]``
works on arrays that contain ``-1`` without masking first.

Site keys (``site_h``) use Python's ``hash()`` of the website, like the main
store. They are only ever compared with each other inside one snapshot (to
count websites), never with freshly computed hashes, so a snapshot written by
another process is safe to load.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import repeat
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import numpy as np

from database.wz.store import WzStore
from shared import wz_taxonomy

if TYPE_CHECKING:
    from database.columnar_store import CompanyColumnStore
    from database.connection import Database

logger = logging.getLogger(__name__)

#: Bump when the on-disk layout changes — older files are rebuilt.
WZ_STORE_FORMAT_VERSION = 1
#: Codes per website: primary + three secondary.
CODES_PER_SITE = 4
#: "No code" in a code column.
NO_CODE = -1

_STORE_FILE = "wz_codes.npz"
_META_FILE = "wz_codes.meta.json"


# ---------------------------------------------------------------------------
# Node index
# ---------------------------------------------------------------------------

class WZNodeIndex:
    """Integer index over the WZ 2025 catalog.

    Attributes:
        codes: Node codes in catalog order (parents before children).
        index: ``code → position``.
        levels: int8 level per node.
        ancestors: int16 table of shape ``(n_nodes + 1, 5)``: column ``L-1``
            holds the level-``L`` ancestor of a node (the node itself at its
            own level), ``-1`` above the node's level. The last row is all
            ``-1`` so that ``ancestors[-1]`` (no code) yields nothing.
        catalog_key: Identifies the catalog the positions belong to; a
            cached store built against another catalog is rebuilt.
    """

    def __init__(self, codes: Sequence[str]) -> None:
        self.codes: tuple[str, ...] = tuple(codes)
        self.index: dict[str, int] = {code: pos for pos, code in enumerate(self.codes)}
        n = len(self.codes)
        self.levels = np.zeros(n, dtype=np.int8)
        self.ancestors = np.full((n + 1, 5), NO_CODE, dtype=np.int16)
        for pos, code in enumerate(self.codes):
            route = wz_taxonomy.path(code)
            self.levels[pos] = len(route)
            for depth, step in enumerate(route):
                self.ancestors[pos, depth] = self.index[step]
        self.catalog_key = f"{wz_taxonomy.snapshot()}|{n}"

    @property
    def n_nodes(self) -> int:
        """Number of catalog nodes."""
        return len(self.codes)

    @classmethod
    @lru_cache(maxsize=1)
    def default(cls) -> "WZNodeIndex":
        """The index over the loaded catalog (built once per process)."""
        return cls([node.code for node in wz_taxonomy.all_nodes()])

    def code_of(self, pos: int) -> str:
        """Code at a position."""
        return self.codes[pos]

    def covered_mask(self, codes: Sequence[str]) -> np.ndarray:
        """Nodes inside the subtree of any of *codes*.

        Args:
            codes: Assigned codes of any level (unknown ones are ignored).

        Returns:
            bool array of length ``n_nodes + 1``; the last slot (no code) is
            always False.
        """
        mask = np.zeros(self.n_nodes + 1, dtype=bool)
        roots = [self.index[c] for c in codes if c in self.index]
        if not roots:
            return mask
        hits = np.isin(self.ancestors[:-1], np.asarray(roots, dtype=np.int16))
        mask[:-1] = hits.any(axis=1)
        return mask


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

@dataclass
class WZAligned:
    """WZ codes lined up with the rows of a main company store.

    Attributes:
        codes: int16 ``(n_main, 4)`` node positions, ``-1`` = none.
        analysed: bool per row: the company's website has a current verdict
            (coded or refused). False = not analysed yet.
    """

    codes: np.ndarray
    analysed: np.ndarray


class WZCodeStore:
    """Every analysed company's current codes, one row per company.

    Args:
        ids: int64 company ids, sorted ascending.
        junk: bool ``junk_website`` per row.
        site_h: int64 website hash per row (sites shared by companies repeat).
        codes: int16 ``(n, 4)`` node positions, ``-1`` = none. A row whose
            first column is ``-1`` is a refusal ("nicht zuordenbar").
        catalog_key: :attr:`WZNodeIndex.catalog_key` the positions refer to.
    """

    def __init__(self, ids: np.ndarray, junk: np.ndarray, site_h: np.ndarray,
                 codes: np.ndarray, catalog_key: str) -> None:
        self.ids = ids
        self.junk = junk
        self.site_h = site_h
        self.codes = codes
        self.catalog_key = catalog_key
        self.n = int(ids.shape[0])

    @classmethod
    def empty(cls, index: Optional[WZNodeIndex] = None) -> "WZCodeStore":
        """A store without rows."""
        index = index or WZNodeIndex.default()
        return cls(np.empty(0, np.int64), np.empty(0, bool), np.empty(0, np.int64),
                   np.empty((0, CODES_PER_SITE), np.int16), index.catalog_key)

    @property
    def refused(self) -> np.ndarray:
        """bool per row: the verdict was a refusal."""
        return self.codes[:, 0] == NO_CODE

    @property
    def nbytes(self) -> int:
        """Approximate memory footprint in bytes."""
        return sum(a.nbytes for a in (self.ids, self.junk, self.site_h, self.codes))

    def aligned_to(self, company_store: CompanyColumnStore) -> WZAligned:
        """Line the codes up with another store's rows by company id.

        Args:
            company_store: Anything with a sorted int64 ``ids`` array and
                ``n`` (a ``CompanyColumnStore``).

        Returns:
            Codes and the analysed flag per row of *company_store*; a company
            missing here (not analysed, or added after this snapshot) gets
            ``-1`` codes and ``analysed=False``.
        """
        main_ids = company_store.ids
        n_main = int(company_store.n)
        codes = np.full((n_main, CODES_PER_SITE), NO_CODE, dtype=np.int16)
        analysed = np.zeros(n_main, dtype=bool)
        if self.n == 0 or n_main == 0:
            return WZAligned(codes, analysed)
        pos = np.clip(np.searchsorted(self.ids, main_ids), 0, self.n - 1)
        found = self.ids[pos] == main_ids
        codes[found] = self.codes[pos[found]]
        analysed[found] = True
        return WZAligned(codes, analysed)

    def save_npz(self, path: "Path | str") -> None:
        """Write the store atomically (tmp file + replace)."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = {"version": WZ_STORE_FORMAT_VERSION, "n": self.n,
                "catalog_key": self.catalog_key}
        tmp = path.with_suffix(".tmp.npz")
        with open(tmp, "wb") as handle:
            np.savez(handle, ids=self.ids, junk=self.junk, site_h=self.site_h,
                     codes=self.codes,
                     meta_json=np.frombuffer(json.dumps(meta).encode("utf-8"), np.uint8))
        tmp.replace(path)

    @classmethod
    def load_npz(cls, path: "Path | str") -> "WZCodeStore":
        """Read a :meth:`save_npz` file.

        Raises:
            ValueError: Wrong format version or a damaged file.
            OSError: The file cannot be read.
        """
        with np.load(Path(path)) as data:
            meta = json.loads(bytes(data["meta_json"]).decode("utf-8"))
            if meta.get("version") != WZ_STORE_FORMAT_VERSION:
                raise ValueError(f"WZ store version {meta.get('version')} != "
                                 f"{WZ_STORE_FORMAT_VERSION}")
            store = cls(data["ids"], data["junk"], data["site_h"], data["codes"],
                        meta.get("catalog_key", ""))
        if store.n != meta.get("n") or store.codes.shape != (store.n, CODES_PER_SITE):
            raise ValueError("WZ store row count mismatch")
        return store


class WZCodeStoreBuilder:
    """Ingest ``(id, junk, site_key, c1, c2, c3, c4)`` rows in chunks.

    Each chunk is transposed once and every column is converted by C-level
    loops (``zip``, ``map``): at 2.4M rows this is several times faster than
    per-row Python code.

    Args:
        index: Node index the codes are mapped onto.
    """

    def __init__(self, index: Optional[WZNodeIndex] = None) -> None:
        self._index = index or WZNodeIndex.default()
        # Code text -> position; None (no code) -> NO_CODE; unknown -> -2.
        self._lookup: dict[str | None, int] = dict(self._index.index)
        self._lookup[None] = NO_CODE
        self._ids: list[np.ndarray] = []
        self._junk: list[np.ndarray] = []
        self._site: list[np.ndarray] = []
        self._codes: list[np.ndarray] = []
        self.unknown_codes = 0

    def add_rows(self, rows: Sequence[Sequence]) -> None:
        """Add one chunk of query rows.

        Args:
            rows: ``(company_id, junk, site_key, c1, c2, c3, c4)``. ``site_key``
                identifies the website (an int64 hash, or the website text,
                which is hashed here); ``c1`` None marks a refusal. Codes the
                catalog does not know count in :attr:`unknown_codes` and are
                treated as absent.
        """
        if not rows:
            return
        n = len(rows)
        ids, junk, sites, *code_cols = zip(*rows)
        self._ids.append(np.fromiter(ids, np.int64, n))
        self._junk.append(np.fromiter(junk, bool, n))
        if isinstance(sites[0], str) or sites[0] is None:
            sites = map(hash, (site or "" for site in sites))
        self._site.append(np.fromiter(sites, np.int64, n))
        block = np.empty((n, CODES_PER_SITE), dtype=np.int16)
        for col, values in enumerate(code_cols):
            mapped = np.fromiter(map(self._lookup.get, values, repeat(-2)), np.int16, n)
            unknown = mapped == -2
            if unknown.any():
                self.unknown_codes += int(unknown.sum())
                mapped[unknown] = NO_CODE
            block[:, col] = mapped
        self._codes.append(block)

    def finalize(self) -> WZCodeStore:
        """Build the store, rows sorted by company id."""
        if not self._ids:
            return WZCodeStore.empty(self._index)
        ids = np.concatenate(self._ids)
        order = np.argsort(ids, kind="stable")
        store = WZCodeStore(ids[order], np.concatenate(self._junk)[order],
                            np.concatenate(self._site)[order],
                            np.concatenate(self._codes)[order], self._index.catalog_key)
        if self.unknown_codes:
            logger.warning(f"WZ code store: {self.unknown_codes} codes not in the "
                           f"catalog were ignored")
        return store


# ---------------------------------------------------------------------------
# Counts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WZCounts:
    """Companies and websites per tree node.

    Attributes:
        primary: int64 per node: non-junk companies whose primary code lies
            in the node's subtree.
        any: int64 per node: non-junk companies with at least one code in
            the subtree (each company once).
        sites_primary: Like ``primary``, counting each website once.
        sites_any: Like ``any``, counting each website once.
        companies: Analysed non-junk companies (coded + refused).
        coded: Of those, with at least one code.
        refused: Of those, refused ("nicht zuordenbar").
        sites: Analysed websites with at least one non-junk company.
        not_analysed: Non-junk companies with a website in the main store
            that have no verdict yet; None when no main store was given.
    """

    primary: np.ndarray
    any: np.ndarray
    sites_primary: np.ndarray
    sites_any: np.ndarray
    companies: int
    coded: int
    refused: int
    sites: int
    not_analysed: Optional[int] = None


def _site_groups(store: WZCodeStore) -> tuple[np.ndarray, np.ndarray]:
    """One representative row per website, and its number of companies.

    Junk companies are left out. Every company of a website carries the
    website's codes, so counting each website once with its company count as
    weight gives company and website numbers in one pass.

    Returns:
        ``(rows, weights)``: row indexes into the store and int64 weights.
    """
    rows = np.flatnonzero(~store.junk)
    if rows.size == 0:
        return rows, np.zeros(0, dtype=np.int64)
    order = rows[np.argsort(store.site_h[rows])]
    keys = store.site_h[order]
    starts = np.flatnonzero(np.r_[True, keys[1:] != keys[:-1]])
    weights = np.diff(np.r_[starts, keys.size]).astype(np.int64)
    return order[starts], weights


def _weighted_bincount(flat: np.ndarray, weights: np.ndarray, n_nodes: int
                       ) -> tuple[np.ndarray, np.ndarray]:
    """``(sum of weights, number of entries)`` per node."""
    companies = np.bincount(flat, weights=weights, minlength=n_nodes)
    return np.rint(companies).astype(np.int64), np.bincount(flat, minlength=n_nodes)


def _count_primary(codes: np.ndarray, weights: np.ndarray, index: WZNodeIndex
                   ) -> tuple[np.ndarray, np.ndarray]:
    """Per node: (companies, websites) whose primary code lies in its subtree."""
    ancestors = index.ancestors[codes[:, 0]]  # (m, 5)
    valid = ancestors >= 0
    flat_weights = np.broadcast_to(weights[:, None], ancestors.shape)[valid]
    return _weighted_bincount(ancestors[valid], flat_weights, index.n_nodes)


def _count_any(codes: np.ndarray, weights: np.ndarray, index: WZNodeIndex
               ) -> tuple[np.ndarray, np.ndarray]:
    """Per node: (companies, websites) with any code in its subtree, each once."""
    companies = np.zeros(index.n_nodes, dtype=np.int64)
    sites = np.zeros(index.n_nodes, dtype=np.int64)
    for depth in range(index.ancestors.shape[1]):
        level = index.ancestors[codes, depth]  # (m, 4)
        for col in range(1, CODES_PER_SITE):  # a node counted once per row
            seen = (level[:, :col] == level[:, col:col + 1]).any(axis=1)
            level[seen, col] = NO_CODE
        valid = level >= 0
        flat_weights = np.broadcast_to(weights[:, None], level.shape)[valid]
        add_companies, add_sites = _weighted_bincount(level[valid], flat_weights,
                                                      index.n_nodes)
        companies += add_companies
        sites += add_sites
    return companies, sites


def _not_analysed(main_store: CompanyColumnStore, aligned: WZAligned) -> int:
    """Non-junk companies with a website and no verdict in the main store."""
    has_site = (main_store.website_h != 0) & ~main_store.junk
    return int(np.count_nonzero(has_site & ~aligned.analysed))


def count_by_node(store: WZCodeStore, index: Optional[WZNodeIndex] = None,
                  main_store: Optional[CompanyColumnStore] = None,
                  aligned: Optional[WZAligned] = None) -> WZCounts:
    """Count companies and websites per node.

    Args:
        store: The WZ snapshot.
        index: Node index (default: the loaded catalog).
        main_store: Optional ``CompanyColumnStore`` for the "not analysed yet"
            figure.
        aligned: ``store.aligned_to(main_store)`` if already computed.

    Returns:
        The counts.
    """
    index = index or WZNodeIndex.default()
    rows, weights = _site_groups(store)
    site_codes = store.codes[rows]
    refused = site_codes[:, 0] == NO_CODE
    primary, sites_primary = _count_primary(site_codes, weights, index)
    any_, sites_any = _count_any(site_codes, weights, index)
    not_analysed = None
    if main_store is not None:
        aligned = aligned if aligned is not None else store.aligned_to(main_store)
        not_analysed = _not_analysed(main_store, aligned)
    companies = int(weights.sum())
    refused_companies = int(weights[refused].sum())
    return WZCounts(
        primary=primary, any=any_, sites_primary=sites_primary, sites_any=sites_any,
        companies=companies, coded=companies - refused_companies,
        refused=refused_companies, sites=int(rows.size), not_analysed=not_analysed,
    )


# ---------------------------------------------------------------------------
# Disk cache
# ---------------------------------------------------------------------------

def _read_meta(cache_dir: Path) -> Optional[dict]:
    """The cache's meta file, or None when absent or unreadable."""
    try:
        return json.loads((cache_dir / _META_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_cached_wz_store(cache_dir: "Path | str", identity: Optional[str],
                         index: Optional[WZNodeIndex] = None
                         ) -> Optional[tuple[WZCodeStore, Optional[list]]]:
    """The cached store of this database, fresh or not.

    Args:
        cache_dir: Cache directory.
        identity: ``store_snapshot.db_identity(db)``.
        index: Node index the store must have been built against.

    Returns:
        ``(store, fingerprint it was built at)``, or None when there is no
        usable cache for this database and catalog.
    """
    cache_dir = Path(cache_dir)
    index = index or WZNodeIndex.default()
    meta = _read_meta(cache_dir)
    if (identity is None or meta is None
            or meta.get("format_version") != WZ_STORE_FORMAT_VERSION
            or meta.get("db_identity") != identity
            or meta.get("catalog_key") != index.catalog_key):
        return None
    try:
        store = WZCodeStore.load_npz(cache_dir / _STORE_FILE)
    except (OSError, ValueError, KeyError) as exc:
        logger.warning(f"WZ code cache unreadable, rebuilding: {exc}")
        return None
    if store.catalog_key != index.catalog_key:
        return None
    return store, meta.get("fingerprint")


def write_cached_wz_store(cache_dir: "Path | str", store: WZCodeStore,
                          identity: str, fingerprint: list) -> None:
    """Write the store and then its meta file (the meta marks it complete)."""
    cache_dir = Path(cache_dir)
    store.save_npz(cache_dir / _STORE_FILE)
    meta = {"format_version": WZ_STORE_FORMAT_VERSION, "db_identity": identity,
            "catalog_key": store.catalog_key, "fingerprint": fingerprint,
            "rows": store.n}
    tmp = cache_dir / (_META_FILE + ".tmp")
    tmp.write_text(json.dumps(meta), encoding="utf-8")
    tmp.replace(cache_dir / _META_FILE)


class WZLoadCancelled(Exception):
    """A WZ code load was stopped on request (the app is closing)."""


def load_or_build_wz_store(db: Database, cache_dir: "Path | str",
                           on_stale: Optional[Callable[[WZCodeStore], None]] = None,
                           should_stop: Optional[Callable[[], bool]] = None
                           ) -> WZCodeStore:
    """The WZ snapshot, from disk when provably fresh, else from the DB.

    Stale-while-revalidate: when the cache exists but is out of date,
    *on_stale* receives it first, so the UI can show the old numbers while
    the fresh ones are read.

    Args:
        db: A connected ``Database``; the codes are read through
            ``WzStore(db)``, the cache is keyed on ``db_identity(db)``.
        cache_dir: Cache directory.
        on_stale: Called with an outdated cached store before the rebuild.
        should_stop: Polled between steps and fetched chunks; True stops
            the load.

    Returns:
        The store.

    Raises:
        WZLoadCancelled: *should_stop* said so.
        Exception: Whatever ``load_wz_code_store`` raises (the caller reports
            it; there is no silent empty fallback for the campaign filter).
    """
    wz = WzStore(db)
    from database.store_snapshot import db_identity

    identity = db_identity(db)
    fingerprint = wz.get_wz_fingerprint()
    cached = read_cached_wz_store(cache_dir, identity)
    if cached is not None and fingerprint is not None and cached[1] == list(fingerprint):
        logger.info(f"WZ code cache HIT: {cached[0].n} companies")
        return cached[0]
    if cached is not None and on_stale is not None:
        on_stale(cached[0])
    if should_stop is not None and should_stop():
        raise WZLoadCancelled()
    started = time.perf_counter()
    store = (wz.load_wz_code_store(should_stop=should_stop) if should_stop is not None
             else wz.load_wz_code_store())
    logger.info(f"WZ code store read: {store.n} companies in "
                f"{time.perf_counter() - started:.1f}s")
    if identity is not None and fingerprint is not None:
        try:
            if wz.get_wz_fingerprint() == fingerprint:
                write_cached_wz_store(cache_dir, store, identity, list(fingerprint))
            else:
                logger.info("WZ code cache not saved: data changed during the read")
        except OSError as exc:
            logger.warning(f"WZ code cache save failed (non-fatal): {exc}")
    return store


__all__ = [
    "CODES_PER_SITE",
    "NO_CODE",
    "WZ_STORE_FORMAT_VERSION",
    "WZAligned",
    "WZCodeStore",
    "WZCodeStoreBuilder",
    "WZCounts",
    "WZLoadCancelled",
    "WZNodeIndex",
    "count_by_node",
    "load_or_build_wz_store",
    "read_cached_wz_store",
    "write_cached_wz_store",
]
