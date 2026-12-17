"""Benchmark the columnar FilterEngine on synthetic data. Manual run:

    python test/benchmark_filter_engine.py [n_rows]

Not a pytest module — measures store build time, memory footprint, cold and
warm ``recompute_all``, per-rule marginals, and ``get_included`` at scale
(default 1M rows, the pre-Overture target being ~4–10M).
"""
from __future__ import annotations

import random
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database.columnar_store import StoreBuilder  # noqa: E402
from database.dedup_settings import DeduplicationSettings  # noqa: E402
from database.filter_engine import EngineParams, FilterEngine  # noqa: E402


class SyntheticColumnarDB:
    """DB stub: streams generated rows into the store builder."""

    def __init__(self, n: int, seed: int = 1) -> None:
        self.n = n
        self.seed = seed
        self._sent_this: dict[int, datetime] | None = None
        self._sent_all: dict[int, datetime] | None = None

    @property
    def filter_data(self):
        """This fake also plays the ``db.filter_data`` repository."""
        return self

    def load_filter_data_columnar(self):
        rng = random.Random(self.seed)
        cities = [f"Stadt {i}" for i in range(12000)] + ["Berlin", "München", ""]
        industries = [f"Branche {i}" for i in range(800)] + [""]
        ai_cats = [f"Kategorie {i}" for i in range(60)]
        ai_subs = [f"Sub {i}" for i in range(2000)]
        sources = ["osm_de", "osm_at", "manual", "web"]
        plzs = [f"{rng.randint(1000, 99999):05d}" for _ in range(8000)]
        ceos = [f"Vorname{i} Nachname{i}" for i in range(self.n // 3)] + [
            "unavailable", "",
        ]
        builder = StoreBuilder()
        form_ready: set[int] = set()
        t0 = time.perf_counter()
        for i in range(self.n):
            cid = i + 1
            if rng.random() < 0.3:
                form_ready.add(cid)
            row = (
                cid,
                f"info@firma{rng.randint(0, self.n // 2)}.de" if rng.random() < 0.8 else None,
                f"https://firma{rng.randint(0, self.n // 2)}.de" if rng.random() < 0.9 else None,
                rng.choice(ceos),
                rng.choice(["M", "F", None]),
                rng.choice(["DE", "DE", "DE", "AT", "CH", None]),
                rng.choice(plzs),
                rng.choice(cities),
                rng.choice(industries),
                f"+49 30 {rng.randint(1000, self.n)}" if rng.random() < 0.6 else None,
                f"Straße {rng.randint(1, self.n // 5)}",
                rng.random() < 0.08,
                rng.choice(ai_cats),
                rng.choice(ai_subs),
                rng.choice(sources),
            )
            builder.add_row(row, form_ready)
        gen_s = time.perf_counter() - t0
        t0 = time.perf_counter()
        store = builder.finalize()
        print(f"  row generation+ingest: {gen_s:6.1f} s")
        print(f"  finalize (sort+concat): {time.perf_counter() - t0:6.2f} s")
        return store

    def _sent(self, share: float, seed: int) -> dict[int, datetime]:
        rng = random.Random(seed)
        now = datetime.now()
        return {
            rng.randint(1, self.n): now - timedelta(days=rng.randint(0, 700))
            for _ in range(int(self.n * share))
        }

    def load_sent_history(self, profile_id):
        if self._sent_this is None:
            self._sent_this = self._sent(0.05, self.seed + 1)
        return self._sent_this

    def load_sent_history_all_profiles(self):
        if self._sent_all is None:
            self._sent_all = {**self._sent(0.10, self.seed + 2),
                              **self.load_sent_history("")}
        return self._sent_all


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
    print(f"Benchmark: {n:,} synthetic companies")
    db = SyntheticColumnarDB(n)

    engine = FilterEngine()
    t0 = time.perf_counter()
    engine.load(db, "bench-profile")
    print(f"engine.load total:        {time.perf_counter() - t0:6.2f} s")
    store = engine._ctx.store
    print(f"store memory:             {store.nbytes / 1e6:6.0f} MB "
          f"({store.nbytes / max(store.n, 1):.0f} B/company)")

    params = EngineParams(
        campaign_type="email",
        require_ceo=True,
        exclude_contacted_months=0,
        exclude_contacted_any_months=6,
        filter_countries=["DE"],
        filter_plz_list=["1%", "80331"],
        filter_city_tags=["%stadt 1%", "%berlin%"],
        filter_industry_tags=["%branche 1%"],
        filter_industry_exclude_tags=["%branche 99%"],
        filter_source_tags=["osm%"],
        dedup=DeduplicationSettings(
            same_website=True, same_email_months=0, same_ceo_months=0,
            same_phone=True, same_address_weeks=0,
        ),
    )

    t0 = time.perf_counter()
    engine.recompute_all(params)
    print(f"recompute_all (cold, all rules): {time.perf_counter() - t0:6.3f} s")

    t0 = time.perf_counter()
    engine.recompute_all(params)
    print(f"recompute_all (warm, cache hit): {time.perf_counter() - t0:6.3f} s")

    params2 = EngineParams(**{**params.__dict__, "filter_city_tags": ["%stadt 2%"]})
    t0 = time.perf_counter()
    engine.recompute_all(params2)
    print(f"recompute_all (one geo change):  {time.perf_counter() - t0:6.3f} s")

    t0 = time.perf_counter()
    total = engine.count()
    marginals = {r: engine.marginal(r) for r in (
        "require_ceo", "skip_this", "skip_any", "industry_exclude",
        "same_website", "same_email", "same_ceo", "same_phone", "same_address",
    )}
    print(f"count() + 9 marginals:           {time.perf_counter() - t0:6.3f} s")

    t0 = time.perf_counter()
    included = engine.get_included()
    print(f"get_included():                  {time.perf_counter() - t0:6.3f} s")
    print(f"result: {total:,} included, marginals: {marginals}")
    assert total == len(included)


if __name__ == "__main__":
    main()
