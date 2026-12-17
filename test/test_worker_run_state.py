"""The typed accessors of state a worker has only while it runs.

ty reported every ``self._db.<repo>`` and ``self._config.llm.<call>`` of the
enrichment workers, because the attribute is None outside ``run()``. They now
read it through an accessor that raises ``RuntimeError`` when it is missing;
before, the same call failed with an ``AttributeError`` on None, and the
callers' ``except Exception`` caught both alike.

1. Outside a run each accessor raises ``RuntimeError``.
2. Inside one it returns the object the run set.
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from workers.enrichment_worker import EnrichmentConfig, EnrichmentWorker
from workers.osm_import_worker import OsmImportConfig, OsmImportWorker
from workers.unified_enrichment_worker import UnifiedEnrichmentConfig, UnifiedEnrichmentWorker


def _enricher(llm: object = None) -> EnrichmentWorker:
    return EnrichmentWorker(EnrichmentConfig(llm=llm), MagicMock())


def _unified(llm: object = None) -> UnifiedEnrichmentWorker:
    return UnifiedEnrichmentWorker(UnifiedEnrichmentConfig(llm=llm), MagicMock())


@pytest.mark.parametrize(
    "read",
    [
        lambda: _enricher()._own_db,
        lambda: _enricher()._llm,
        lambda: _unified()._llm,
        lambda: OsmImportWorker(OsmImportConfig(), MagicMock())._overpass,
    ],
    ids=["enricher db", "enricher llm", "unified llm", "osm overpass"],
)
def test_outside_a_run_the_accessor_raises(read: Callable[[], object]):
    with pytest.raises(RuntimeError):
        read()


def test_inside_a_run_the_accessors_return_what_the_run_set():
    llm, db, api = object(), object(), object()
    enricher = _enricher(llm)
    enricher._db = db  # what run() sets
    assert enricher._own_db is db
    assert enricher._llm is llm
    assert _unified(llm)._llm is llm
    osm = OsmImportWorker(OsmImportConfig(), MagicMock())
    osm._api = api  # what run() sets
    assert osm._overpass is api
