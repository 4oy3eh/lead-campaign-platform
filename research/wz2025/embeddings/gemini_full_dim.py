"""Gemini embedding at full width (3072) instead of production's 1536, same texts.

    python research/wz2025/embeddings/gemini_full_dim.py

Writes vectors_g3072.npz in embed_local.py's layout (then: embed_local.py
--tag g3072 reads it) and records the spend in the lab ledger.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "retrieval"))
import rlib  # noqa: E402 - imported after the sys.path setup above

WIDTH = 3072


def main() -> None:
    """Embed codes, snippets and documents at full width; save and record cost."""
    from enrichment.wz_classifier.embeddings import EmbeddingConfig, GeminiEmbedder

    out = HERE / f"vectors_g{WIDTH}.npz"
    if out.exists():
        print("exists:", out)
        return
    inputs = json.loads((HERE / "inputs.json").read_text("utf-8"))
    config = replace(EmbeddingConfig(), output_dimensionality=WIDTH)
    embedder = GeminiEmbedder(rlib.api_key(), config)
    official = embedder.embed_documents(inputs["official"])
    snippets = embedder.embed_documents(inputs["snippets"])
    docs = embedder.embed_queries([d["text"] for d in inputs["docs"]])
    snip = snippets.reshape(len(inputs["codes"]), inputs["snippets_per_code"], -1)
    usd = embedder.usage.estimated_cost_usd(config.model)
    meta = {"model": config.model, "dims": WIDTH, "usd": round(usd, 4)}
    np.savez_compressed(out, official=official.astype(np.float32), snip=snip.astype(np.float32),
                        docs=docs.astype(np.float32), meta=json.dumps(meta))
    rlib.record(f"embed gemini-001 at {WIDTH} dims (codes+snippets+637 docs)",
                len(inputs["docs"]), usd)
    print(json.dumps(meta))


if __name__ == "__main__":
    main()
