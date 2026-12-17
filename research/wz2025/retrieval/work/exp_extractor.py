"""Lever 5 (HyDE upper bound): a stronger extractor, dev documents only.

    python work/exp_extractor.py

Compares the area rankings of gemini-2.5-flash-lite and gemini-3.1-flash-lite
(both prompt v2) on the dev documents both have, free recall at k10 / k15.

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
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import cands  # noqa: E402 - imported after the sys.path setup above
import rlib  # noqa: E402 - imported after the sys.path setup above
from exp_areas import area_texts  # noqa: E402 - imported after the sys.path setup above


def areas_of(model: str, dataset: str) -> dict[str, list[dict]]:
    """key -> v2 areas of one extractor model."""
    path = rlib.WORK / f"areas_{model}_{dataset}_v2.jsonl"
    rows = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    return {r["key"]: r["areas"] for r in rows}


def lists_for(model: str, dataset: str, keys: list[str], strategy: str,
              per_area: int) -> dict[str, list[str]]:
    """Merged lists (doc ranking + area rankings) for one extractor."""
    codes = cands._space()[0]
    docs = rlib.doc_vectors(dataset)
    areas = areas_of(model, dataset)
    out = {}
    for key in keys:
        texts = [area_texts(a, "title_kw") for a in areas.get(key, [])]
        vecs = (rlib.embed_cached(texts, "RETRIEVAL_QUERY", f"areas v2 {model} {dataset}")
                if texts else np.zeros((0, 1536), np.float32))
        drank = [codes[j] for j in np.argsort(-cands.score(docs[key], "mix"))[:60]]
        aranks = [[codes[j] for j in np.argsort(-cands.score(v, "mix"))[:60]] for v in vecs]
        if strategy == "areas_only":
            out[key] = cands.merge(aranks[0] if aranks else drank, aranks[1:], "rr", 30)
        else:
            out[key] = cands.merge(drank, aranks, strategy, 30, 0, per_area)
    return out


def main() -> None:
    """Print the comparison."""
    models = ("gemini-2.5-flash-lite", "gemini-3.1-flash-lite")
    keys = {ds: sorted(set(areas_of(models[0], ds)) & set(areas_of(models[1], ds))
                       & {i.key for i in rlib.items(ds)}) for ds in ("golden", "multi")}
    print({ds: len(k) for ds, k in keys.items()})
    for model in models:
        n_areas = np.mean([len(areas_of(model, "multi").get(k, [])) for k in keys["multi"]])
        for label, strategy, per_area in (("areas only", "areas_only", 1), ("rr", "rr", 1),
                                          ("areas x2 then doc", "areas_then_doc", 2)):
            lists = {ds: lists_for(model, ds, keys[ds], strategy, per_area)
                     for ds in ("golden", "multi")}
            print(rlib.recall_line(f"{model[7:]} {label}", lists["golden"], lists["multi"],
                                   ks=(10, 15)), f"areas/site {n_areas:.2f}")


if __name__ == "__main__":
    main()
