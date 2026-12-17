"""Dump everything a local embedding test needs, plus the Gemini baseline vectors.

    python research/wz2025/embeddings/dump_inputs.py      (project Python, not the venv)

Writes research/wz2025/embeddings/inputs.json (codes, official description texts, 4
snippets per code, documents with split and gold codes) and baseline_gemini.npz
(the production index matrix, the snippet tensor and the document vectors), so
embed_local.py can run in its own venv without the project's dependencies.

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "retrieval"))
sys.path.insert(0, str(HERE.parent / "retrieval" / "work"))
import rlib  # noqa: E402 - imported after the sys.path setup above
from exp_snippets import load_snippet_matrix  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Write inputs.json and baseline_gemini.npz."""
    from enrichment.wz_classifier.descriptions import build_all
    from enrichment.wz_classifier.index import SNIPPETS_PER_CODE, load_snippet_texts

    codes, official, snip = load_snippet_matrix()
    descriptions = build_all()
    snippets = load_snippet_texts(codes)
    docs, doc_vectors = [], []
    for dataset in ("golden", "multi"):
        texts = rlib.doc_texts(dataset)
        vectors = rlib.doc_vectors(dataset)
        for item in rlib.items(dataset, "all"):
            docs.append({"key": item.key, "dataset": dataset, "split": None,
                         "gold": item.gold, "text": texts[item.key]})
            doc_vectors.append(vectors[item.key])
    splits = json.loads((rlib.DATA / "splits.json").read_text("utf-8"))
    for doc in docs:
        doc["split"] = splits[doc["dataset"]].get(doc["key"])
    (HERE / "inputs.json").write_text(json.dumps({
        "codes": codes, "official": [descriptions[c] for c in codes],
        "snippets_per_code": SNIPPETS_PER_CODE, "snippets": snippets, "docs": docs},
        ensure_ascii=False), encoding="utf-8")
    np.savez_compressed(HERE / "baseline_gemini.npz", official=official.astype(np.float32),
                        snip=snip.astype(np.float32),
                        docs=np.stack(doc_vectors).astype(np.float32))
    print(f"{len(codes)} codes, {len(snippets)} snippets, {len(docs)} documents "
          f"({sum(d['dataset'] == 'golden' for d in docs)} golden)")


if __name__ == "__main__":
    main()
