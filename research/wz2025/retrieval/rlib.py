"""Shared helpers of the retrieval experiments (research/wz2025/retrieval).

Loads the production index, the document vectors of both lab datasets and
measures free recall of in-memory candidate lists the same way as
``lab.offered`` does for files.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
LAB = HERE.parent
APP = LAB.parents[1]  # the app root, two levels above research/wz2025
for path in (str(APP), str(LAB / "harness")):
    if path not in sys.path:
        sys.path.insert(0, path)

import lab  # noqa: E402 - imported after the sys.path setup above

DATA = LAB / "data"
CANDS = DATA / "candidates"
WORK = HERE / "work"
WORK.mkdir(exist_ok=True)

# gemini-embedding-001, interactive list price per 1M input tokens and the
# production estimate of 4 characters per token.
EMBED_USD_PER_CHAR = 0.15 / 1_000_000 / 4.0


def api_key() -> str:
    """The Gemini key from config.json."""
    from config_manager import ReadOnlyConfig
    from enrichment.wz_classifier.embeddings import resolve_api_key

    return resolve_api_key(ReadOnlyConfig(APP / "config.json"))


def embedder():
    """A production GeminiEmbedder (gemini-embedding-001, 1536 dims)."""
    from enrichment.wz_classifier.embeddings import GeminiEmbedder

    return GeminiEmbedder(api_key())


def genai_client():
    """A google-genai client with the lab's timeout."""
    return lab._client()


def index():
    """The shipped WZ index (983 Unterklassen)."""
    from enrichment.wz_classifier.index import load_index

    return load_index()


def doc_keys(dataset: str) -> list[str]:
    """Keys of a dataset's documents in file order."""
    if dataset == "golden":
        rows = json.loads((DATA / "golden_docs.json").read_text("utf-8"))
        return [r["site"] for r in rows]
    rows = json.loads((DATA / "multi_docs.json").read_text("utf-8"))
    return [r["key"] for r in rows]


def doc_texts(dataset: str) -> dict[str, str]:
    """key -> document text."""
    if dataset == "golden":
        rows = json.loads((DATA / "golden_docs.json").read_text("utf-8"))
        return {r["site"]: r["text"] for r in rows}
    rows = json.loads((DATA / "multi_docs.json").read_text("utf-8"))
    return {r["key"]: r["text"] for r in rows}


def doc_vectors(dataset: str) -> dict[str, np.ndarray]:
    """key -> production document vector."""
    if dataset == "golden":
        vectors = np.load(DATA / "golden_queries_001.npz")["vectors"]
        return dict(zip(doc_keys("golden"), vectors))
    data = np.load(DATA / "multi_queries_001.npz")
    return dict(zip([str(k) for k in data["keys"]], data["vectors"]))


def items(dataset: str, split: str = "dev") -> list:
    """lab items of a split (gold codes, main first)."""
    return lab.load_items(dataset, split)


def recall(cands: dict[str, list], dataset: str, split: str = "dev",
           k: int = 10) -> dict:
    """lab.offered for an in-memory candidates dict {key: [code, ...] or [[code, s]]}."""
    main = others = others_hit = xdiv = xdiv_hit = 0
    its = [i for i in items(dataset, split) if i.gold and i.key in cands]
    for item in its:
        top = [c if isinstance(c, str) else c[0] for c in cands[item.key][:k]]
        main += item.gold[0] in top
        for code in dict.fromkeys(item.gold[1:]):
            others += 1
            others_hit += code in top
            if code[:2] != item.gold[0][:2]:
                xdiv += 1
                xdiv_hit += code in top
    n = max(len(its), 1)
    return {"n": len(its), "k": k, "main": main / n,
            "others": others_hit / max(others, 1), "others_n": others,
            "xdiv": xdiv_hit / max(xdiv, 1), "xdiv_n": xdiv}


def recall_line(name: str, golden: dict, multi: dict, ks=(10, 15, 20)) -> str:
    """One row: golden main and multi main / others / xdiv at each k."""
    parts = [f"{name:28}"]
    for k in ks:
        g = recall(golden, "golden", k=k) if golden else None
        m = recall(multi, "multi", k=k) if multi else None
        parts.append(f"k{k}: g {g['main']:.1%} " if g else f"k{k}: g -     ")
        if m:
            parts.append(f"mm {m['main']:.0%} mo {m['others']:.1%} mx {m['xdiv']:.0%} |")
    return " ".join(parts)


def save_candidates(name: str, dataset: str, cands: dict[str, list]) -> Path:
    """Write data/candidates/<name>_<dataset>.json ({key: [[code, score]]})."""
    out = {}
    for key, rows in cands.items():
        out[key] = [[r, 0.0] if isinstance(r, str) else [r[0], float(r[1])] for r in rows]
    path = CANDS / f"{name}_{dataset}.json"
    path.write_text(json.dumps(out), encoding="utf-8")
    return path


def embed_cached(texts: list[str], task: str, label: str) -> np.ndarray:
    """Embed with the production model through a disk cache (work/emb_<task>.pkl).

    Only texts not in the cache are sent; their cost goes into the ledger
    under *label*.
    """
    import pickle

    path = WORK / f"emb_{task}.pkl"
    cache = pickle.loads(path.read_bytes()) if path.exists() else {}
    todo = list(dict.fromkeys(t for t in texts if t not in cache))
    if todo:
        emb = embedder()
        vectors = emb.embed(todo, task)
        for text, vector in zip(todo, vectors):
            cache[text] = vector.astype(np.float32)
        path.write_bytes(pickle.dumps(cache))
        usd = emb.usage.estimated_cost_usd(emb.config.model)
        record(f"embed {label} ({task})", len(todo), usd)
        print(f"embedded {len(todo)} texts ({emb.usage.characters} chars), ${usd:.4f}")
    return np.stack([cache[t] for t in texts]) if texts else np.zeros((0, 1536), np.float32)


def settings_for(model: str, max_output_tokens: int = 2048):
    """JudgeSettings for a free-form JSON call (prices, thinking off/minimal)."""
    from enrichment.wz_classifier import batch

    spec = batch.JUDGE_MODELS[model]
    if spec.thinking_budget:
        return batch.JudgeSettings(model=model, thinking_budget=0, temperature=0.0,
                                   max_output_tokens=max_output_tokens)
    return batch.JudgeSettings(model=model, thinking_level="minimal",
                               temperature=batch.MODEL_DEFAULT_TEMPERATURE,
                               max_output_tokens=max_output_tokens)


def llm_json(client, settings, prompt: str, schema: dict,
             attempts: int = 7) -> tuple[dict, float]:
    """One structured call with retry on 429/5xx; returns (parsed JSON, usd)."""
    import time

    from enrichment.wz_classifier import batch
    from enrichment.wz_classifier.judge import parse_json_object

    delay = 5.0
    for attempt in range(attempts):
        try:
            response = client.models.generate_content(
                model=settings.model, contents=prompt,
                config=settings.generation_config(schema))
            break
        except Exception as exc:  # noqa: BLE001 - classified below
            code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            transient = code in (429, 500, 502, 503, 504) or "timed out" in str(exc).lower()
            if not transient or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 90.0)
    usage = batch.usage_of(response)
    cost = settings.cost_usd(usage) if usage is not None else 0.0
    return parse_json_object(batch.text_of(response) or ""), cost


def record(variant: str, documents: int, usd: float, dataset: str = "-") -> None:
    """One ledger line for spending outside run.py."""
    lab.record({"agent": "retrieval", "variant": variant, "dataset": dataset,
                "split": "dev", "documents": documents, "usd": round(usd, 5)})
