"""Embed data/multi_docs.json once with the production embedder.

Writes data/multi_queries_001.npz (keys, vectors in that file's order) and
checks the vectors against the cached production candidates.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
import json

import numpy as np

import rlib


def main() -> None:
    """Embed, save, verify, record the cost."""
    out = rlib.DATA / "multi_queries_001.npz"
    rows = json.loads((rlib.DATA / "multi_docs.json").read_text("utf-8"))
    if out.exists():
        print("exists:", out)
    else:
        emb = rlib.embedder()
        vectors = emb.embed_queries([r["text"] for r in rows])
        np.savez_compressed(out, keys=np.array([r["key"] for r in rows]),
                            vectors=vectors.astype(np.float32))
        usd = emb.usage.estimated_cost_usd(emb.config.model)
        rlib.record("embed multi_docs (multi_queries_001.npz)", len(rows), usd, "multi")
        print(f"embedded {len(rows)}, chars {emb.usage.characters}, ${usd:.4f}")
    vecs = rlib.doc_vectors("multi")
    base = rlib.lab.load_candidates("baseline", "multi")
    idx = rlib.index()
    same10 = same1 = 0
    for key, vector in vecs.items():
        ours = [c.code for c in idx.search(vector, 10)]
        theirs = [c for c, _ in base[key][:10]]
        same1 += ours[0] == theirs[0]
        same10 += set(ours) == set(theirs)
    print(f"top-1 equal {same1}/{len(vecs)}, top-10 set equal {same10}/{len(vecs)}")


if __name__ == "__main__":
    main()
