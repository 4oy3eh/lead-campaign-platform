"""Build the lab's frozen inputs once: documents, baseline candidates, splits.

Run from the repository root:  python research/wz2025/harness/build_data.py

Writes into research/wz2025/data/:
- multi_docs.json        [{key, text, language}] for the multi-activity set
                         (key = website), from the crawl cache;
- golden_docs.json       (already copied; key = "site");
- candidates/baseline_golden.json, baseline_multi.json
                         {key: [[code, cosine], ...]} 20 deep, the production
                         retrieval (gemini-embedding-001, shipped index);
- splits.json            {"golden": {key: dev|test}, "multi": {...}}.

Historical: needs the production crawl database (through the app's
`config.json`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
import json
import sys
from pathlib import Path

import numpy as np

LAB = Path(__file__).resolve().parents[1]
APP = LAB.parents[1]  # the app root, two levels above research/wz2025
sys.path.insert(0, str(APP))

from enrichment.site_extractor.cache import from_json  # noqa: E402 - imported after the sys.path setup above
from config_manager import ReadOnlyConfig  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier.batch import open_database  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier.index import load_index  # noqa: E402 - imported after the sys.path setup above

sys.path.insert(0, str(LAB / "harness"))
from lab import split_of  # noqa: E402 - imported after the sys.path setup above

DATA = LAB / "data"


def build_multi(db) -> tuple[list[dict], dict]:
    """Documents and cached 20-deep candidates of the multi-activity sites."""
    key = json.loads((DATA / "multi" / "key.json").read_text("utf-8"))
    docs, candidates = [], {}
    for row in key:
        website = row["website"]
        (compact,) = db.read("SELECT compact_doc FROM site_crawl_cache "
                             "WHERE website = %s", (website,))[0]
        doc = from_json(compact if isinstance(compact, str) else json.dumps(compact))
        docs.append({"key": website, "text": doc.assembled_text,
                     "language": doc.language or "de"})
        cached = db.read("SELECT candidates FROM wz_retrieval_cache "
                         "WHERE website = %s LIMIT 1", (website,))
        if not cached:
            raise SystemExit(f"no cached candidates for {website}")
        candidates[website] = [[c, float(s)] for c, s in cached[0][0]]
    return docs, candidates


def build_golden() -> dict:
    """20-deep vector candidates of the golden documents."""
    rows = json.loads((DATA / "golden_docs.json").read_text("utf-8"))
    vectors = np.load(DATA / "golden_queries_001.npz")["vectors"]
    index = load_index()
    return {row["site"]: [[c.code, float(c.score)] for c in index.search(vector, 20)]
            for row, vector in zip(rows, vectors)}


def main() -> None:
    db = open_database(ReadOnlyConfig(APP / "config.json"))
    multi_docs, multi_candidates = build_multi(db)
    (DATA / "multi_docs.json").write_text(
        json.dumps(multi_docs, ensure_ascii=False), encoding="utf-8")
    (DATA / "candidates" / "baseline_multi.json").write_text(
        json.dumps(multi_candidates), encoding="utf-8")
    golden_candidates = build_golden()
    (DATA / "candidates" / "baseline_golden.json").write_text(
        json.dumps(golden_candidates), encoding="utf-8")
    splits = {"golden": {k: split_of(k) for k in golden_candidates},
              "multi": {d["key"]: split_of(d["key"]) for d in multi_docs}}
    (DATA / "splits.json").write_text(json.dumps(splits, indent=0), encoding="utf-8")
    for name, split in splits.items():
        dev = sum(v == "dev" for v in split.values())
        print(f"{name}: {len(split)} documents, dev {dev}, test {len(split) - dev}")


if __name__ == "__main__":
    main()
