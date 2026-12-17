"""Columnar storage for the in-memory campaign filter engine.

Replaces ``dict[int, CompanyRecord]`` as the FilterEngine data backbone.
Instead of ~600 bytes of Python objects + strings per company, each company
costs ~100 bytes spread across numpy arrays:

- ``ids``                 int64, sorted ascending (row order == id order)
- categorical columns     int32 dictionary codes + list of unique strings
                          (country, plz, city, industry, source)
- boolean flags           junk, has_form, ceo_ok
- dedup key hashes        int64 (website, email, phone, ceo, 2 address keys,
                          3 organisation keys); 0 is the "no value" sentinel

Dictionary encoding is the key trick for LIKE filters: a pattern like
``%berlin%`` is evaluated against the ~12k unique city strings once, then
mapped over the code column with a vectorised lookup — never against
millions of raw strings.

Dedup keys use Python's built-in ``hash()`` (SipHash, 64-bit, C speed).
Hashes are only ever compared within one process, so per-process hash
randomisation is harmless. Collision probability at 10M distinct keys is
~5e-6 (birthday bound over 2^64); a collision would merge two unrelated
companies into one dedup group — an acceptable, astronomically rare error
for campaign filtering. A non-empty string hashing to exactly 0 would be
treated as "no value"; same order of (non-)probability.

Scalability: memory is ~1.0 GB at 10M companies (vs several GB of Python
objects), and the builder ingests rows in chunks so a streaming DB cursor
never materialises the full row list. If the dataset outgrows RAM, this
store is the swap point for an embedded OLAP backend (DuckDB) — the
FilterEngine API stays unchanged.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Mapping, Sequence

import numpy as np

from shared import org_key

if TYPE_CHECKING:
    from database.connection import Database
    from database.filter_engine import CompanyRecord

logger = logging.getLogger(__name__)

#: Rows per builder chunk before Python lists are flushed to numpy arrays.
_CHUNK_ROWS = 65536

#: Bump when the on-disk snapshot layout changes — older files are rebuilt.
#: v2 added the organisation dedup key columns; v3 dropped the legacy AI
#: industry category / subcategory columns (campaigns filter by WZ codes now).
SNAPSHOT_FORMAT_VERSION = 3

#: Categorical column names, in canonical order.
CATEGORICAL_COLUMNS = (
    "country", "plz", "city", "industry", "source",
)


def key_hash(value: str) -> int:
    """Return the int64 dedup-key hash for *value*; 0 means "no value".

    Args:
        value: Normalised key string (already lowercased/stripped by caller
            where the rule semantics require it).

    Returns:
        Built-in ``hash()`` of the string, or 0 for an empty string.
    """
    return hash(value) if value else 0


@dataclass(slots=True)
class EncodedColumn:
    """Dictionary-encoded string column.

    Attributes:
        codes: int32 array mapping each row to an index in ``uniques``.
        uniques: Unique strings; ``uniques[codes[row]]`` is the row's value.
    """

    codes: np.ndarray
    uniques: list[str]

    def lookup_mask(self, matched_uniques: np.ndarray) -> np.ndarray:
        """Expand a per-unique boolean array to a per-row boolean mask.

        Args:
            matched_uniques: bool array aligned with ``self.uniques``.

        Returns:
            bool array aligned with rows.
        """
        return matched_uniques[self.codes]


class _Encoder:
    """Incremental dictionary encoder for one categorical column."""

    __slots__ = ("_index", "uniques")

    def __init__(self) -> None:
        self._index: dict[str, int] = {}
        self.uniques: list[str] = []

    def encode(self, value: str) -> int:
        code = self._index.get(value)
        if code is None:
            code = len(self.uniques)
            self._index[value] = code
            self.uniques.append(value)
        return code


class _ChunkedInt:
    """Append-only int column flushed to numpy chunks to cap peak memory."""

    __slots__ = ("_chunks", "_buf", "_dtype")

    def __init__(self, dtype: np.dtype) -> None:
        self._chunks: list[np.ndarray] = []
        self._buf: list[int] = []
        self._dtype = dtype

    def append(self, value: int) -> None:
        self._buf.append(value)
        if len(self._buf) >= _CHUNK_ROWS:
            self._flush()

    def extend(self, values: list) -> None:
        """Append many values at once (one list op instead of N calls)."""
        self._buf.extend(values)
        if len(self._buf) >= _CHUNK_ROWS:
            self._flush()

    def _flush(self) -> None:
        if self._buf:
            self._chunks.append(np.asarray(self._buf, dtype=self._dtype))
            self._buf = []

    def finalize(self) -> np.ndarray:
        self._flush()
        if not self._chunks:
            return np.empty(0, dtype=self._dtype)
        out = np.concatenate(self._chunks)
        self._chunks = []
        return out


class CompanyColumnStore:
    """Immutable columnar snapshot of the companies table for filtering.

    Build via :class:`StoreBuilder` (streaming rows) or
    :meth:`from_records` (legacy ``dict[int, CompanyRecord]`` path).
    All arrays are aligned by row; ``ids`` is sorted ascending, so the
    row order equals the id order (rules rely on this: "lowest id wins"
    is "lowest row index wins").
    """

    def __init__(
        self,
        ids: np.ndarray,
        categoricals: dict[str, EncodedColumn],
        junk: np.ndarray,
        has_form: np.ndarray,
        ceo_ok: np.ndarray,
        website_h: np.ndarray,
        email_h: np.ndarray,
        phone_h: np.ndarray,
        ceo_h: np.ndarray,
        addr1_h: np.ndarray,
        addr2_h: np.ndarray,
        org_dom_h: np.ndarray,
        org_mail_h: np.ndarray,
        org_name_h: np.ndarray,
    ) -> None:
        self.ids = ids
        self.n = int(ids.shape[0])
        self.categoricals = categoricals
        self.junk = junk
        self.has_form = has_form
        self.ceo_ok = ceo_ok
        self.website_h = website_h
        self.email_h = email_h
        self.phone_h = phone_h
        self.ceo_h = ceo_h
        self.addr1_h = addr1_h
        self.addr2_h = addr2_h
        self.org_dom_h = org_dom_h
        self.org_mail_h = org_mail_h
        self.org_name_h = org_name_h
        # Lazily-built sorted orders for dedup grouping, keyed by kind.
        # Key columns are immutable, so these persist for the store lifetime;
        # warm_dedup_orders() prebuilds them off the UI thread.
        self._dedup_order: dict[str, np.ndarray] = {}

    # -----------------------------------------------------------------
    # Constructors
    # -----------------------------------------------------------------
    @classmethod
    def empty(cls) -> "CompanyColumnStore":
        """Return a store with zero rows (load-failure fallback)."""
        return StoreBuilder().finalize()

    @classmethod
    def from_records(cls, records: Mapping[int, CompanyRecord]) -> "CompanyColumnStore":
        """Build a store from the legacy ``dict[int, CompanyRecord]`` shape.

        Compatibility path for record dicts (``load_filter_data()``, the
        test stand-ins). Peak memory includes the record dict
        itself, so this path is for small/legacy datasets; PostgreSQL uses the
        streaming builder instead.

        Args:
            records: Mapping id -> CompanyRecord (fields already normalised).

        Returns:
            New CompanyColumnStore.
        """
        builder = StoreBuilder()
        for rec in records.values():
            builder.add_record(rec)
        return builder.finalize()

    # -----------------------------------------------------------------
    # Lookups
    # -----------------------------------------------------------------
    def rows_for_ids(self, ids: Iterable[int]) -> np.ndarray:
        """Return row indices for company *ids* that exist in the store.

        Args:
            ids: Company IDs (any iterable; unknown IDs are dropped).

        Returns:
            int64 array of row indices.
        """
        query = np.fromiter(ids, dtype=np.int64)
        if query.size == 0 or self.n == 0:
            return np.empty(0, dtype=np.int64)
        pos = np.searchsorted(self.ids, query)
        pos = np.clip(pos, 0, self.n - 1)
        found = self.ids[pos] == query
        return pos[found]

    def mask_for_ids(self, ids: Iterable[int]) -> np.ndarray:
        """Return a per-row bool mask marking the given company *ids*."""
        mask = np.zeros(self.n, dtype=bool)
        rows = self.rows_for_ids(ids)
        if rows.size:
            mask[rows] = True
        return mask

    def timestamps_for(self, sent: dict[int, datetime]) -> np.ndarray:
        """Convert a sent-history dict to a per-row epoch-seconds array.

        Rows never contacted get NaN (never excluded by any cutoff).
        ``datetime.min`` entries (legacy sentinel for "sent, date unknown")
        map to -inf: excluded by "ever" cutoffs, kept by finite cutoffs —
        matching the set-based engine's ``sent_at >= datetime.min`` logic.

        Args:
            sent: Mapping company_id -> latest sent_at datetime.

        Returns:
            float64 array aligned with rows.
        """
        ts = np.full(self.n, np.nan, dtype=np.float64)
        if not sent or self.n == 0:
            return ts
        ids_arr = np.fromiter(sent.keys(), dtype=np.int64, count=len(sent))
        vals = np.fromiter(
            (dt_to_epoch(v) for v in sent.values()),
            dtype=np.float64,
            count=len(sent),
        )
        pos = np.searchsorted(self.ids, ids_arr)
        pos = np.clip(pos, 0, self.n - 1)
        found = self.ids[pos] == ids_arr
        ts[pos[found]] = vals[found]
        return ts

    # -----------------------------------------------------------------
    # Dedup grouping support
    # -----------------------------------------------------------------
    #: Key columns backing each dedup kind. Kinds with more than one column
    #: group over all of them at once (see :meth:`dedup_entries`).
    _DEDUP_KEY_COLUMNS: dict[str, tuple[str, ...]] = {
        "website": ("website_h",),
        "email": ("email_h",),
        "phone": ("phone_h",),
        "ceo": ("ceo_h",),
        "address": ("addr1_h", "addr2_h"),
        "organisation": ("org_dom_h", "org_mail_h", "org_name_h"),
    }

    #: Dedup key kinds; 'address' and 'organisation' group over several keys.
    DEDUP_KINDS = tuple(_DEDUP_KEY_COLUMNS)

    def dedup_entries(self, kind: str) -> tuple[np.ndarray, np.ndarray]:
        """Return ``(keys_sorted, rows_sorted)`` for dedup grouping.

        Entries are sorted by key with zero ("no value") keys removed; within
        equal keys, rows stay in ascending order (stable sort). Multi-column
        kinds concatenate their key columns into one entry stream, so a row
        appears once per non-zero key it owns and a collision on any single
        key groups the rows — matching the legacy single-dict implementation,
        where every alternative key went into the same dictionary.

        The expensive argsort is computed once per kind and cached — key
        columns are immutable for the store's lifetime.

        Args:
            kind: One of :data:`DEDUP_KINDS`.

        Returns:
            Tuple of int64 arrays (sorted keys, matching row indices).
        """
        empty = np.empty(0, dtype=np.int64)
        if self.n == 0:
            return empty, empty
        columns = self._DEDUP_KEY_COLUMNS[kind]
        order = self._dedup_order.get(kind)
        if order is None:
            if len(columns) == 1:
                keys = getattr(self, columns[0])
            else:
                keys = np.concatenate([getattr(self, c) for c in columns])
            full = np.argsort(keys, kind="stable")
            order = full[keys[full] != 0]
            self._dedup_order[kind] = order
        if order.size == 0:
            return empty, empty
        if len(columns) == 1:
            return getattr(self, columns[0])[order], order
        # Entry i of column k lives at offset k*n, so the row is order % n and
        # the owning column is order // n.
        rows = order % self.n
        stacked = np.stack([getattr(self, c) for c in columns])
        keys_sorted = stacked[order // self.n, rows]
        return keys_sorted, rows

    def warm_dedup_orders(self) -> None:
        """Prebuild all dedup sort orders (idempotent).

        Called from the engine's background load so the first UI-thread
        ``recompute_all`` never pays the O(n log n) sorts.
        """
        for kind in self.DEDUP_KINDS:
            self.dedup_entries(kind)

    # -----------------------------------------------------------------
    # Disk snapshot (single .npz file: arrays + JSON meta entry)
    # -----------------------------------------------------------------
    _HASH_FIELDS = ("website_h", "email_h", "phone_h", "ceo_h",
                    "addr1_h", "addr2_h",
                    "org_dom_h", "org_mail_h", "org_name_h")
    _FLAG_FIELDS = ("junk", "has_form", "ceo_ok")

    def save_npz(self, path: "Path | str") -> None:
        """Write the full store to *path* atomically (tmp file + replace).

        The snapshot embeds everything needed to reconstruct the store:
        all numpy arrays plus a JSON meta entry with the format version and
        the categorical unique-string lists. Dedup sort orders are NOT
        stored — they are rebuilt by ``warm_dedup_orders()`` after load.

        Hash-randomisation note: the dedup key hashes were produced with the
        writing process's ``hash()`` seed, but they are only ever compared
        against each other and against the 0 sentinel — never against
        freshly computed hashes — so reloading them in another process is
        safe. Any future incremental merge must NOT mix snapshot hashes
        with hashes computed in the current process.
        """
        path = Path(path)
        arrays: dict[str, np.ndarray] = {"ids": self.ids}
        for name in self._FLAG_FIELDS + self._HASH_FIELDS:
            arrays[name] = getattr(self, name)
        for cname, col in self.categoricals.items():
            arrays[f"codes_{cname}"] = col.codes
        meta = {
            "version": SNAPSHOT_FORMAT_VERSION,
            "n": self.n,
            "uniques": {c: col.uniques for c, col in self.categoricals.items()},
        }
        arrays["meta_json"] = np.frombuffer(
            json.dumps(meta).encode("utf-8"), dtype=np.uint8
        )
        tmp = path.with_suffix(".tmp.npz")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as fh:
            np.savez(fh, allow_pickle=True, **arrays)
        tmp.replace(path)
        logger.info(
            "CompanyColumnStore snapshot saved: %d rows -> %s", self.n, path
        )

    @classmethod
    def load_npz(cls, path: "Path | str") -> "CompanyColumnStore":
        """Reconstruct a store from a :meth:`save_npz` snapshot.

        Raises:
            Exception: on any read/format/version problem — callers fall
                back to a full DB rebuild.
        """
        with np.load(Path(path)) as data:
            meta = json.loads(bytes(data["meta_json"]).decode("utf-8"))
            if meta.get("version") != SNAPSHOT_FORMAT_VERSION:
                raise ValueError(
                    f"snapshot version {meta.get('version')} != "
                    f"{SNAPSHOT_FORMAT_VERSION}"
                )
            categoricals = {
                cname: EncodedColumn(
                    codes=data[f"codes_{cname}"],
                    uniques=list(uniques),
                )
                for cname, uniques in meta["uniques"].items()
            }
            store = cls(
                ids=data["ids"],
                categoricals=categoricals,
                junk=data["junk"],
                has_form=data["has_form"],
                ceo_ok=data["ceo_ok"],
                website_h=data["website_h"],
                email_h=data["email_h"],
                phone_h=data["phone_h"],
                ceo_h=data["ceo_h"],
                addr1_h=data["addr1_h"],
                addr2_h=data["addr2_h"],
                org_dom_h=data["org_dom_h"],
                org_mail_h=data["org_mail_h"],
                org_name_h=data["org_name_h"],
            )
        if store.n != meta.get("n"):
            raise ValueError("snapshot row count mismatch")
        logger.info(
            "CompanyColumnStore snapshot loaded: %d rows from %s", store.n, path
        )
        return store

    @property
    def nbytes(self) -> int:
        """Approximate memory footprint of all arrays in bytes."""
        total = self.ids.nbytes
        for col in self.categoricals.values():
            total += col.codes.nbytes + sum(len(u) for u in col.uniques)
        for arr in (self.junk, self.has_form, self.ceo_ok, self.website_h,
                    self.email_h, self.phone_h, self.ceo_h,
                    self.addr1_h, self.addr2_h):
            total += arr.nbytes
        for arr in self._dedup_order.values():
            total += arr.nbytes
        return total


def dt_to_epoch(dt: datetime) -> float:
    """Convert a datetime to epoch seconds; unconvertible values become -inf.

    ``datetime.min.timestamp()`` raises on Windows (pre-epoch); the set-based
    engine treated ``datetime.min`` as "before every cutoff except 'ever'",
    which -inf reproduces exactly.
    """
    try:
        return dt.timestamp()
    except (OSError, OverflowError, ValueError):
        return float("-inf")


class StoreBuilder:
    """Incremental builder: feed rows one by one, then :meth:`finalize`.

    Accepts either raw DB tuples (:meth:`add_row`, matching the column order
    of the ``db.filter_data`` filter SELECT) or ready CompanyRecord objects
    (:meth:`add_record`). Both paths apply identical normalisation, mirroring
    ``db.filter_data.load_filter_data()``.
    """

    _UNAVAILABLE = frozenset({"unavailable", "unbekannt", "unknown", ""})

    def __init__(self) -> None:
        self._ids = _ChunkedInt(np.dtype(np.int64))
        self._encoders = {name: _Encoder() for name in CATEGORICAL_COLUMNS}
        self._codes = {name: _ChunkedInt(np.dtype(np.int32))
                       for name in CATEGORICAL_COLUMNS}
        self._junk = _ChunkedInt(np.dtype(np.bool_))
        self._has_form = _ChunkedInt(np.dtype(np.bool_))
        self._ceo_ok = _ChunkedInt(np.dtype(np.bool_))
        self._hashes = {name: _ChunkedInt(np.dtype(np.int64))
                        for name in ("website", "email", "phone",
                                     "ceo", "addr1", "addr2",
                                     "org_dom", "org_mail", "org_name")}

    def add_row(self, row: Sequence, form_ready_ids: set[int]) -> None:
        """Ingest one raw DB row.

        Expected column order (same as the managers' filter SELECT)::

            id, email, website, ceo_name, ceo_gender, country, plz, city,
            industry, phone, address, junk_website, source, name

        ``name`` may be missing (a backend that predates it).

        Args:
            row: Raw row tuple from the cursor.
            form_ready_ids: Company IDs that have a ready contact form.
        """
        cid = row[0]
        plz = (row[6] or "").strip()
        city = (row[7] or "").strip()
        address = (row[10] or "").strip()
        # Same address-key construction as load_filter_data(): the street
        # part participates in dedup only when plz or city is present.
        addr_part = address.lower()[:20].strip() if (plz or city) else ""
        self._add(
            cid=cid,
            email=(row[1] or "").strip(),
            website=(row[2] or "").strip(),
            ceo_name=(row[3] or "").strip(),
            ceo_gender=(row[4] or "").strip(),
            country=(row[5] or "").strip(),
            plz=plz,
            city=city,
            industry=(row[8] or "").strip(),
            phone=(row[9] or "").strip(),
            junk=bool(row[11]),
            source=(row[12] or "").strip(),
            addr_part=addr_part,
            has_form=(cid in form_ready_ids),
            name=(row[13] or "").strip() if len(row) > 13 else "",
        )

    def add_rows(self, rows: "list[Sequence]", form_ready_ids: set[int]) -> None:
        """Ingest a chunk of raw DB rows (same column order as :meth:`add_row`).

        Semantically identical to calling ``add_row`` per row (enforced by
        ``test_store_snapshot.py``), but processes the chunk column-wise with
        hoisted lookups and one ``extend`` per column — the hot path for the
        streaming loader at millions of rows.
        """
        ids_l: list[int] = []
        junk_l: list[bool] = []
        form_l: list[bool] = []
        ceo_ok_l: list[bool] = []
        code_lists: dict[str, list[int]] = {n: [] for n in CATEGORICAL_COLUMNS}
        encode = {n: self._encoders[n].encode for n in CATEGORICAL_COLUMNS}
        h_web: list[int] = []
        h_email: list[int] = []
        h_phone: list[int] = []
        h_ceo: list[int] = []
        h_a1: list[int] = []
        h_a2: list[int] = []
        h_org_dom: list[int] = []
        h_org_mail: list[int] = []
        h_org_name: list[int] = []
        unavailable = self._UNAVAILABLE
        # Hoisted out of the row loop — this is the streaming hot path.
        reg_domain = org_key.registered_domain
        mail_domain = org_key.email_domain
        name_core = org_key.name_core

        for row in rows:
            cid = row[0]
            email = (row[1] or "").strip()
            website = (row[2] or "").strip()
            ceo_name = (row[3] or "").strip()
            ceo_gender = (row[4] or "").strip()
            country = (row[5] or "").strip()
            plz = (row[6] or "").strip()
            city = (row[7] or "").strip()
            industry = (row[8] or "").strip()
            phone = (row[9] or "").strip()
            address = (row[10] or "").strip()
            addr_part = address.lower()[:20].strip() if (plz or city) else ""

            ids_l.append(cid)
            code_lists["country"].append(encode["country"](country))
            code_lists["plz"].append(encode["plz"](plz))
            code_lists["city"].append(encode["city"](city))
            code_lists["industry"].append(encode["industry"](industry))
            code_lists["source"].append(encode["source"]((row[12] or "").strip()))

            ceo_norm = ceo_name.lower().strip()
            ceo_valid = ceo_norm not in unavailable
            junk_l.append(bool(row[11]))
            form_l.append(cid in form_ready_ids)
            ceo_ok_l.append(ceo_valid and bool(ceo_gender))

            h_web.append(hash(website) if website else 0)
            email_k = email.lower()
            h_email.append(hash(email_k) if email_k else 0)
            h_phone.append(hash(phone) if phone else 0)
            h_ceo.append(hash(ceo_norm) if (ceo_valid and ceo_norm) else 0)
            if addr_part and plz:
                h_a1.append(hash(f"{addr_part}|{plz}"))
            else:
                h_a1.append(0)
            if addr_part and city:
                h_a2.append(hash(f"{addr_part}|{city.lower()[:20]}"))
            else:
                h_a2.append(0)

            org_dom = reg_domain(website)
            h_org_dom.append(hash(org_dom) if org_dom else 0)
            org_mail = mail_domain(email_k)
            h_org_mail.append(hash(org_mail) if org_mail else 0)
            org_name = name_core((row[13] or "").strip() if len(row) > 13 else "")
            h_org_name.append(hash(org_name) if org_name else 0)

        self._ids.extend(ids_l)
        for name in CATEGORICAL_COLUMNS:
            self._codes[name].extend(code_lists[name])
        self._junk.extend(junk_l)
        self._has_form.extend(form_l)
        self._ceo_ok.extend(ceo_ok_l)
        self._hashes["website"].extend(h_web)
        self._hashes["email"].extend(h_email)
        self._hashes["phone"].extend(h_phone)
        self._hashes["ceo"].extend(h_ceo)
        self._hashes["addr1"].extend(h_a1)
        self._hashes["addr2"].extend(h_a2)
        self._hashes["org_dom"].extend(h_org_dom)
        self._hashes["org_mail"].extend(h_org_mail)
        self._hashes["org_name"].extend(h_org_name)

    def add_record(self, rec: CompanyRecord) -> None:
        """Ingest one CompanyRecord (legacy dict-based load path)."""
        # address_key format: "plz|city[:20].lower()|address[:20].lower()",
        # or '' when neither plz nor city is present.
        addr_part = ""
        if rec.address_key:
            parts = rec.address_key.split("|")
            if len(parts) > 2:
                addr_part = parts[2].strip()
        self._add(
            cid=rec.id,
            email=rec.email,
            website=rec.website,
            ceo_name=rec.ceo_name,
            ceo_gender=rec.ceo_gender,
            country=rec.country,
            plz=rec.plz,
            city=rec.city,
            industry=rec.industry,
            phone=rec.phone,
            junk=rec.junk,
            source=rec.source,
            addr_part=addr_part,
            has_form=rec.has_form_ready,
            name=rec.name,
        )

    def _add(
        self,
        cid: int,
        email: str,
        website: str,
        ceo_name: str,
        ceo_gender: str,
        country: str,
        plz: str,
        city: str,
        industry: str,
        phone: str,
        junk: bool,
        source: str,
        addr_part: str,
        has_form: bool,
        name: str = "",
    ) -> None:
        self._ids.append(cid)
        # Loop variable is deliberately not called `name` — that is the
        # company-name parameter, and rebinding it here silently fed the
        # organisation key the string "source".
        for col_name, value in (
            ("country", country), ("plz", plz), ("city", city),
            ("industry", industry), ("source", source),
        ):
            self._codes[col_name].append(self._encoders[col_name].encode(value))

        ceo_norm = ceo_name.lower().strip()
        ceo_valid = ceo_norm not in self._UNAVAILABLE
        self._junk.append(junk)
        self._has_form.append(has_form)
        self._ceo_ok.append(ceo_valid and bool(ceo_gender))

        self._hashes["website"].append(key_hash(website))
        self._hashes["email"].append(key_hash(email.lower()))
        self._hashes["phone"].append(key_hash(phone))
        self._hashes["ceo"].append(key_hash(ceo_norm) if ceo_valid else 0)
        # Two alternative address keys, exactly as the set-based engine
        # built them: "street|plz" and "street|city.lower()[:20]".
        if addr_part and plz:
            self._hashes["addr1"].append(key_hash(f"{addr_part}|{plz}"))
        else:
            self._hashes["addr1"].append(0)
        if addr_part and city:
            self._hashes["addr2"].append(key_hash(f"{addr_part}|{city.lower()[:20]}"))
        else:
            self._hashes["addr2"].append(0)
        # Organisation identity: registrable domain, mail domain and the
        # branch-stripped name core. See shared/org_key.py.
        self._hashes["org_dom"].append(key_hash(org_key.registered_domain(website)))
        self._hashes["org_mail"].append(key_hash(org_key.email_domain(email)))
        self._hashes["org_name"].append(key_hash(org_key.name_core(name)))

    def finalize(self) -> CompanyColumnStore:
        """Materialise all columns, sort rows by company id, return the store."""
        ids = self._ids.finalize()
        order = np.argsort(ids, kind="stable")
        ids = ids[order]

        categoricals = {
            name: EncodedColumn(
                codes=self._codes[name].finalize()[order],
                uniques=self._encoders[name].uniques,
            )
            for name in CATEGORICAL_COLUMNS
        }
        store = CompanyColumnStore(
            ids=ids,
            categoricals=categoricals,
            junk=self._junk.finalize()[order],
            has_form=self._has_form.finalize()[order],
            ceo_ok=self._ceo_ok.finalize()[order],
            website_h=self._hashes["website"].finalize()[order],
            email_h=self._hashes["email"].finalize()[order],
            phone_h=self._hashes["phone"].finalize()[order],
            ceo_h=self._hashes["ceo"].finalize()[order],
            org_dom_h=self._hashes["org_dom"].finalize()[order],
            org_mail_h=self._hashes["org_mail"].finalize()[order],
            org_name_h=self._hashes["org_name"].finalize()[order],
            addr1_h=self._hashes["addr1"].finalize()[order],
            addr2_h=self._hashes["addr2"].finalize()[order],
        )
        logger.debug(
            "CompanyColumnStore built: %d rows, ~%.1f MB",
            store.n, store.nbytes / 1e6,
        )
        return store


def build_store_from_db(db: Database) -> CompanyColumnStore:
    """Build a store from the database through the streaming loader.

    Args:
        db: A ``Database``; reads ``db.filter_data.load_filter_data_columnar()``.

    Returns:
        CompanyColumnStore (empty on load failure).
    """
    return db.filter_data.load_filter_data_columnar()


__all__ = [
    "CATEGORICAL_COLUMNS",
    "SNAPSHOT_FORMAT_VERSION",
    "CompanyColumnStore",
    "EncodedColumn",
    "StoreBuilder",
    "build_store_from_db",
    "dt_to_epoch",
    "key_hash",
]
