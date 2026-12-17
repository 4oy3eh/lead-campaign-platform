"""Build the candidate files of the end-to-end runs (data/candidates/).

    python cands.py            # print the ordering proxies and write the files

Ingredients (all paid for once, cached in work/):
- document vectors (production, RETRIEVAL_QUERY);
- code side: official index vectors and 4 synthetic snippets per code;
- per-site business areas (gemini-2.5-flash-lite) embedded as
  "taetigkeit: stichwoerter" (RETRIEVAL_QUERY).

A list is chosen by a merge of the document ranking with the per-area
rankings, then optionally re-ordered by the document score, so the judge
reads the main activity's candidates first.

Historical: needs the document vectors or embedding caches (`*.npz`, `*.pkl`),
which are not shipped. Kept as the record of how the published numbers were
produced.
"""
from __future__ import annotations

import sys
from functools import lru_cache
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent / "work"))
import rlib
from exp_areas import area_vectors
from exp_snippets import load_snippet_matrix

DEPTH = 60


@lru_cache(maxsize=None)
def _space():
    codes, official, snip = load_snippet_matrix()
    return codes, official, snip


def score(vector: np.ndarray, scorer: str) -> np.ndarray:
    """Code scores of a query vector: off = official, mix = 0.5 off + 0.5 snippet max."""
    _, official, snip = _space()
    if scorer == "off":
        return official @ vector
    return 0.5 * (official @ vector) + 0.5 * (snip @ vector).max(axis=1)


@lru_cache(maxsize=None)
def rankings(dataset: str, doc_s: str, area_s: str, prompt: str = "v1") -> dict:
    """key -> (doc ranking, doc scores by code, [area rankings]) for all docs."""
    codes = _space()[0]
    docs = rlib.doc_vectors(dataset)
    areas = area_vectors("title_kw", prompt)[dataset]
    out = {}
    for key, vector in docs.items():
        dsc = score(vector, doc_s)
        order = np.argsort(-dsc)[:DEPTH]
        drank = [codes[j] for j in order]
        by_code = {codes[j]: float(dsc[j]) for j in np.argsort(-dsc)[:200]}
        aranks = []
        for avec in areas.get(key, np.zeros((0, 1536), np.float32)):
            asc = score(avec, area_s)
            aranks.append([codes[j] for j in np.argsort(-asc)[:DEPTH]])
        out[key] = (drank, by_code, aranks)
    return out


def merge(drank: list[str], aranks: list[list[str]], strategy: str, k: int,
          n_doc: int = 0, per_area: int = 1) -> list[str]:
    """The k codes chosen by a merge strategy, in merge order."""
    out: list[str] = []

    def add(code: str) -> None:
        if code not in out and len(out) < k:
            out.append(code)
    if strategy == "doc":
        pass
    elif strategy == "rr":
        for depth in range(DEPTH):
            add(drank[depth])
            for ranks in aranks:
                add(ranks[depth])
    elif strategy == "doc_then_areas":
        for code in drank[:n_doc]:
            add(code)
        for depth in range(per_area):
            for ranks in aranks:
                add(ranks[depth])
    elif strategy == "areas_then_doc":
        for depth in range(per_area):
            for ranks in aranks:
                add(ranks[depth])
    else:
        raise ValueError(strategy)
    for code in drank:
        add(code)
    return out


def build(dataset: str, doc_s: str, area_s: str, strategy: str, k: int,
          order: str = "merge", n_doc: int = 0, per_area: int = 1,
          prompt: str = "v1") -> dict:
    """{key: [[code, doc score], ...]} for every document of a dataset."""
    out = {}
    for key, (drank, by_code, aranks) in rankings(dataset, doc_s, area_s, prompt).items():
        chosen = merge(drank, aranks, strategy, k, n_doc, per_area)
        if order == "doc":
            chosen.sort(key=lambda c: -by_code.get(c, -1.0))
        out[key] = [[c, by_code.get(c, 0.0)] for c in chosen]
    return out


def build_pools(dataset: str, n1: int, n2: int, main_area: bool = True,
                doc_s: str = "mix", area_s: str = "mix", prompt: str = "v1") -> dict:
    """Two pools: pool 1 (score >= 0) for the main decision, pool 2 (score < 0).

    Pool 1: the document ranking, merged round robin with the first (main)
    area's ranking when *main_area*, n1 codes, sorted by the doc score.
    Pool 2: the best codes of the further areas not in pool 1, round robin
    over the areas, at most n2, stored with a negative score.
    """
    out = {}
    for key, (drank, by_code, aranks) in rankings(dataset, doc_s, area_s, prompt).items():
        first = aranks[:1] if main_area else []
        pool1 = merge(drank, first, "rr", n1)
        pool1.sort(key=lambda c: -by_code.get(c, -1.0))
        pool2: list[str] = []
        for depth in range(DEPTH):
            for ranks in aranks[1:]:
                code = ranks[depth]
                if code not in pool1 and code not in pool2 and len(pool2) < n2:
                    pool2.append(code)
        out[key] = ([[c, by_code.get(c, 0.0)] for c in pool1]
                    + [[c, -1.0 - by_code.get(c, 0.0)] for c in pool2])
    return out


def pool_recall(cands: dict) -> str:
    """Free recall: pool 1 for the main code, both pools for the others."""
    pool1 = {ds: {k: [c for c, s in v if s >= 0] for k, v in cands[ds].items()}
             for ds in cands}
    g1 = rlib.recall(pool1["golden"], "golden", k=99)
    m1 = rlib.recall(pool1["multi"], "multi", k=99)
    m = rlib.recall(cands["multi"], "multi", k=99)
    size = np.mean([len(v) for v in cands["golden"].values()])
    return (f"pool1 g {g1['main']:.1%} mm {m1['main']:.0%} | both mo {m['others']:.1%}"
            f" mx {m['xdiv']:.0%} (pool1 alone mo {m1['others']:.1%}) | mean size {size:.1f}")


def proxy(cands: dict) -> str:
    """golden reference at rank 1 / in top 3 / offered; multi main at rank 1 / top 3."""
    parts = []
    for ds in ("golden", "multi"):
        its = [i for i in rlib.items(ds) if i.gold and i.key in cands[ds]]
        at = {r: sum(i.gold[0] in [c for c, _ in cands[ds][i.key][:r]] for i in its) / len(its)
              for r in (1, 3)}
        parts.append(f"{ds[0]}@1 {at[1]:.1%} {ds[0]}@3 {at[3]:.1%}")
    rec = rlib.recall(cands["multi"], "multi", k=99)
    g = rlib.recall(cands["golden"], "golden", k=99)
    return " | ".join(parts) + (f" | offered g {g['main']:.1%} mm {rec['main']:.0%} "
                                f"mo {rec['others']:.1%} mx {rec['xdiv']:.0%}")


CONFIGS = {
    # name: (doc_s, area_s, strategy, k, order, n_doc, per_area)
    "baseline10": ("off", "off", "doc", 10, "merge", 0, 1),
    "snip10": ("mix", "mix", "doc", 10, "merge", 0, 1),
    "rr10": ("mix", "mix", "rr", 10, "merge", 0, 1),
    "rr10_docorder": ("mix", "mix", "rr", 10, "doc", 0, 1),
    "rr10off_docorder": ("off", "mix", "rr", 10, "doc", 0, 1),
    "d6a10_docorder": ("mix", "mix", "doc_then_areas", 10, "doc", 6, 3),
    "rr15_docorder": ("mix", "mix", "rr", 15, "doc", 0, 1),
    "d8a15_docorder": ("mix", "mix", "doc_then_areas", 15, "doc", 8, 3),
    "a2d15_docorder": ("mix", "mix", "areas_then_doc", 15, "doc", 0, 2),
}


CONFIGS_V2 = {
    # the same merges over the strict (v2) extraction
    "rr10v2_docorder": ("mix", "mix", "rr", 10, "doc", 0, 1),
    "rr15v2_docorder": ("mix", "mix", "rr", 15, "doc", 0, 1),
    "rr8v2_docorder": ("mix", "mix", "rr", 8, "doc", 0, 1),
}
CONFIGS["snip8"] = ("mix", "mix", "doc", 8, "merge", 0, 1)
POOLS = {
    # name: (n1, n2, main area in pool 1, extraction prompt)
    "pool10p3v2": (10, 3, True, "v2"),
    "pool8p3v2": (8, 3, True, "v2"),
    "pool10p5v2": (10, 5, True, "v2"),
}


def main() -> None:
    """Print the proxies of every config; write the files given on the command line."""
    write = set(sys.argv[1:])
    table = [(n, c, "v1") for n, c in CONFIGS.items()]
    table += [(n, c, "v2") for n, c in CONFIGS_V2.items()]
    for name, (doc_s, area_s, strategy, k, order, n_doc, per_area), prompt in table:
        if write and name not in write:
            continue
        cands = {ds: build(ds, doc_s, area_s, strategy, k, order, n_doc, per_area, prompt)
                 for ds in ("golden", "multi")}
        print(f"{name:18} {proxy(cands)}", flush=True)
        if name in write:
            for ds in cands:
                print("  wrote", rlib.save_candidates(f"r_{name}", ds, cands[ds]))
    for name, (n1, n2, main_area, prompt) in POOLS.items():
        if write and name not in write:
            continue
        cands = {ds: build_pools(ds, n1, n2, main_area, prompt=prompt)
                 for ds in ("golden", "multi")}
        print(f"{name:18} {pool_recall(cands)}", flush=True)
        if name in write:
            for ds in cands:
                print("  wrote", rlib.save_candidates(f"r_{name}", ds, cands[ds]))


if __name__ == "__main__":
    main()
