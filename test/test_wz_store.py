"""``WzStore(db)`` on a plain ``Database`` (no facade), and the WZ layer's edges.

The WZ queries themselves are covered in test_wz_storage.py and
test_wz_batch.py. Here:

1. The core ``Database`` has no WZ attribute; ``WzStore`` is built on it.
2. Nothing under ``database/`` imports enrichment, workers, ui or controllers.
3. A run round trip on real PostgreSQL through the core connection, including
   the fingerprint, which reads the core store watermark (``db.filter_data``).

All data is synthetic (``example.de`` domains).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytest.importorskip("psycopg2")

from database.connection import Database  # noqa: E402 - after the importorskip
from database.wz import WZBusyError, WzStore  # noqa: E402 - after the importorskip
from test.repo_helpers import add_company  # noqa: E402 - after the importorskip

#: Packages the database layer must never import.
_FORBIDDEN = ("enrichment", "workers", "ui", "controllers")

_RUN = {
    "classifier_version": "wz-1",
    "wz_version": "WZ 2025",
    "judge_model": "judge-model",
    "top_k": 10,
    "prompt_sha256": "p" * 64,
    "embedding_space_key": "space",
    "index_sha256": "i" * 64,
}


def test_core_database_has_no_wz_attribute() -> None:
    assert not any(name.startswith("wz") for name in dir(Database))
    assert WzStore.WZBusyError is WZBusyError
    assert issubclass(WZBusyError, RuntimeError)


def test_database_layer_imports_no_upper_layer() -> None:
    root = Path(__file__).resolve().parent.parent / "database"
    offenders = []
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            else:
                continue
            offenders += [f"{path.name}: {module}" for module in modules
                          if module.split(".")[0] in _FORBIDDEN]
    assert offenders == []


def test_a_run_round_trip_on_a_plain_database(pg_core_db: Database) -> None:
    wz = WzStore(pg_core_db)
    assert wz.wz_tables_exist(with_added_columns=True)
    company = add_company(pg_core_db, website="https://store-a.example.de")
    run_id, created = wz.get_or_create_wz_run("store-test", _RUN)
    assert created
    stored = wz.store_wz_results(run_id, [{
        "website": "https://store-a.example.de", "content_hash": "h1",
        "outcome": "coded", "codes": [{"code": "70.20.0"}],
    }])
    assert stored == 1
    assert wz.set_wz_run_published(run_id, True) == 1
    codes = wz.get_wz_codes_for_companies([company])
    assert [code["code"] for code in codes[company]] == ["70.20.0"]
    fingerprint = wz.get_wz_fingerprint()
    assert fingerprint is not None and fingerprint[0] == "1"
    wz.delete_wz_run(run_id)
