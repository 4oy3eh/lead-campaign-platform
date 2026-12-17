"""Lever 3: per-activity retrieval from the extracted business areas.

    python work/exp_areas.py

Embeds every area of work/areas_gemini-2.5-flash-lite_<dataset>.jsonl as
RETRIEVAL_QUERY (two text forms, cached), then prints free recall of
merged candidate lists: the document ranking plus the best codes per area.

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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from exp_snippets import load_snippet_matrix

MODEL = "gemini-2.5-flash-lite"


def area_texts(area: dict, form: str) -> str:
    """The query text of one area."""
    if form == "title":
        return area["taetigkeit"].strip()
    return f"{area['taetigkeit'].strip()}: {area['stichwoerter'].strip()}"


def load_areas(dataset: str, prompt: str = "v1") -> dict[str, list[dict]]:
    """key -> areas (main first) of an extraction prompt version."""
    suffix = "" if prompt == "v1" else f"_{prompt}"
    path = rlib.WORK / f"areas_{MODEL}_{dataset}{suffix}.jsonl"
    rows = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    return {r["key"]: r["areas"] for r in rows}


def area_vectors(form: str, prompt: str = "v1") -> dict[str, dict[str, np.ndarray]]:
    """{dataset: {key: matrix [areas, dim]}} for one text form (embedded once)."""
    out = {}
    for ds in ("golden", "multi"):
        areas = load_areas(ds, prompt)
        texts = [area_texts(a, form) for key in areas for a in areas[key]]
        vecs = rlib.embed_cached(texts, "RETRIEVAL_QUERY", f"areas {form} {prompt} {ds}")
        out[ds], pos = {}, 0
        for key in areas:
            n = len(areas[key])
            out[ds][key] = vecs[pos:pos + n]
            pos += n
    return out


def build(doc_rank: list[str], area_ranks: list[list[str]], strategy: str,
          n_doc: int, per_area: int) -> list[str]:
    """Merge a document ranking with per-area rankings into one list."""
    out: list[str] = []

    def add(code):
        if code not in out:
            out.append(code)
    if strategy == "doc_then_areas":
        for code in doc_rank[:n_doc]:
            add(code)
        for depth in range(per_area):
            for ranks in area_ranks:
                add(ranks[depth])
    elif strategy == "rr":   # round robin doc, area1, area2, ...
        for depth in range(50):
            add(doc_rank[depth])
            for ranks in area_ranks:
                add(ranks[depth])
    elif strategy == "areas_then_doc":
        for depth in range(per_area):
            for ranks in area_ranks:
                add(ranks[depth])
        for code in doc_rank[:n_doc]:
            add(code)
    for code in doc_rank:   # fill to depth
        add(code)
    return out


def main() -> None:
    """Print free recall of merged lists."""
    codes, official, snip = load_snippet_matrix()

    def score_official(v):
        return official @ v

    def score_mix(v):
        return 0.5 * (official @ v) + 0.5 * (snip @ v).max(axis=1)

    scorers = {"off": score_official, "mix": score_mix}
    docs = {ds: rlib.doc_vectors(ds) for ds in ("golden", "multi")}
    for form in ("title", "title_kw"):
        avecs = area_vectors(form)
        for doc_s in ("off", "mix"):
            for area_s in ("off", "mix"):
                ranked = {}
                for ds in ("golden", "multi"):
                    ranked[ds] = {}
                    for item in rlib.items(ds):
                        dsc = scorers[doc_s](docs[ds][item.key])
                        drank = [codes[j] for j in np.argsort(-dsc)[:60]]
                        aranks = []
                        for av in avecs[ds].get(item.key, np.zeros((0, 1536))):
                            asc = scorers[area_s](av)
                            aranks.append([codes[j] for j in np.argsort(-asc)[:60]])
                        ranked[ds][item.key] = (drank, aranks)
                configs = [("areas only rr", "areas_only", 0, 0),
                           ("rr doc/areas", "rr", 0, 0),
                           ("doc6 + areas", "doc_then_areas", 6, 3),
                           ("doc8 + areas", "doc_then_areas", 8, 3),
                           ("doc10 + areas", "doc_then_areas", 10, 3),
                           ("areas1 + doc", "areas_then_doc", 50, 1),
                           ("areas2 + doc", "areas_then_doc", 50, 2)]
                for label, strat, n_doc, per_area in configs:
                    lists = {}
                    for ds in ranked:
                        lists[ds] = {}
                        for key, (drank, aranks) in ranked[ds].items():
                            if strat == "areas_only":
                                lists[ds][key] = build(aranks[0] if aranks else drank,
                                                       aranks[1:], "rr", 0, 0)
                            else:
                                lists[ds][key] = build(drank, aranks, strat, n_doc, per_area)
                    name = f"{form[:8]} d:{doc_s} a:{area_s} {label}"
                    print(rlib.recall_line(name, lists["golden"], lists["multi"]), flush=True)


if __name__ == "__main__":
    main()
