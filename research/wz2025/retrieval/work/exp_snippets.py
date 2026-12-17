"""Lever 2: synthetic website snippets per code as extra code-side vectors.

    python work/exp_snippets.py

Embeds work/snippets_gemini-3.1-flash-lite.jsonl (RETRIEVAL_DOCUMENT, cached
in work/emb_RETRIEVAL_DOCUMENT.pkl), saves the code-side matrix to
work/snip_matrix.npz and prints free recall of several scoring rules.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the document vectors or embedding caches (`*.npz`,
`*.pkl`), which are not shipped. Kept as the record of how the published
numbers were produced.
"""
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rlib


def load_snippet_matrix() -> tuple[list[str], np.ndarray, np.ndarray]:
    """(codes in index order, official matrix, snippet tensor [codes, 4, dim])."""
    idx = rlib.index()
    codes = [str(c) for c in idx.codes]
    out = rlib.WORK / "snip_matrix.npz"
    if out.exists():
        data = np.load(out)
        return codes, idx.matrix, data["snip"]
    path = rlib.WORK / "snippets_gemini-3.1-flash-lite.jsonl"
    rows = {r["code"]: r["snippets"] for r in map(json.loads, path.read_text("utf-8").splitlines())}
    per = 4
    texts, owner = [], []
    for code in codes:
        snippets = (rows.get(code) or [])[:per]
        while len(snippets) < per:   # pad with the first one (rare)
            snippets.append(snippets[0] if snippets else code)
        texts.extend(snippets)
        owner.extend([code] * per)
    vectors = rlib.embed_cached(texts, "RETRIEVAL_DOCUMENT", "snippets 983x4")
    snip = vectors.reshape(len(codes), per, -1)
    np.savez_compressed(out, snip=snip.astype(np.float32))
    return codes, idx.matrix, snip


def rank_all(score_fn, codes, depth=50) -> dict:
    """{dataset: {key: [codes best first]}} for a score function of a doc vector."""
    out = {}
    for ds in ("golden", "multi"):
        vecs = rlib.doc_vectors(ds)
        keys = [i.key for i in rlib.items(ds)]
        out[ds] = {}
        for key in keys:
            scores = score_fn(vecs[key])
            order = np.argsort(-scores)[:depth]
            out[ds][key] = [codes[j] for j in order]
    return out


def main() -> None:
    """Print free recall for official / snippet / mixed code vectors."""
    codes, official, snip = load_snippet_matrix()
    mean_snip = snip.mean(axis=1)
    mean_snip /= np.linalg.norm(mean_snip, axis=1, keepdims=True)

    def official_fn(v):
        return official @ v

    def snip_max(v):
        return (snip @ v).max(axis=1)

    def snip_mean(v):
        return mean_snip @ v

    def mix(alpha, fn):
        def f(v):
            return alpha * (official @ v) + (1 - alpha) * fn(v)
        return f

    def maxall(v):
        return np.maximum(official @ v, (snip @ v).max(axis=1))

    rows = [("official (baseline)", official_fn), ("snippets max", snip_max),
            ("snippets mean-vec", snip_mean), ("max(official, snippets)", maxall)]
    for alpha in (0.3, 0.5, 0.7):
        rows.append((f"mix {alpha} off + max snip", mix(alpha, snip_max)))
        rows.append((f"mix {alpha} off + mean snip", mix(alpha, snip_mean)))
    for name, fn in rows:
        ranked = rank_all(fn, codes)
        print(rlib.recall_line(name, ranked["golden"], ranked["multi"]), flush=True)


if __name__ == "__main__":
    main()
