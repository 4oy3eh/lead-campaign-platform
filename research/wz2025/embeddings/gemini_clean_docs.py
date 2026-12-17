"""Embed the cleaned site documents with the production Gemini embedder and score them.

    python research/wz2025/embeddings/gemini_clean_docs.py

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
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
import rlib  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Embed cleaned docs (RETRIEVAL_QUERY, 1536), save, record the spend."""
    from enrichment.wz_classifier.embeddings import GeminiEmbedder

    out = HERE / "docs_gemini-clean.npy"
    inputs = json.loads((HERE / "inputs.json").read_text("utf-8"))
    if not out.exists():
        cleaned = json.loads((HERE / "docs_clean.json").read_text("utf-8"))
        embedder = GeminiEmbedder(rlib.api_key())
        vectors = embedder.embed_queries([cleaned[d["key"]] for d in inputs["docs"]])
        np.save(out, vectors.astype(np.float32))
        usd = embedder.usage.estimated_cost_usd(embedder.config.model)
        rlib.record("embed 637 cleaned docs (gemini-001 1536)", len(inputs["docs"]), usd)
        print(f"${usd:.4f}")


if __name__ == "__main__":
    main()
