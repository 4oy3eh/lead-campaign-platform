"""Free recall tables of the report, against the current labels (dev).

    python work/final_tables.py

Part 1: every in-memory configuration at k = 10 / 15 / 20.
Part 2: lab.offered of every candidates file the end-to-end runs used.

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import cands  # noqa: E402 - imported after the sys.path setup above
import rlib  # noqa: E402 - imported after the sys.path setup above

KS = (10, 15, 20)


def row(name: str, lists: dict) -> str:
    """One markdown row: g / mm / mo / mx at each k."""
    cells = [name]
    for k in KS:
        g = rlib.recall(lists["golden"], "golden", k=k)
        m = rlib.recall(lists["multi"], "multi", k=k)
        cells += [f"{g['main']:.1%}", f"{m['main']:.0%}", f"{m['others']:.1%}",
                  f"{m['xdiv']:.0%}"]
    return "| " + " | ".join(cells) + " |"


def divers(drank: list[str], cap: int) -> list[str]:
    """At most *cap* codes per division first, the rest after."""
    out, rest, count = [], [], {}
    for code in drank:
        if count.get(code[:2], 0) < cap:
            out.append(code)
            count[code[:2]] = count.get(code[:2], 0) + 1
        else:
            rest.append(code)
    return out + rest


def hybrid(dataset: str, doc_s: str, weight: float) -> dict:
    """Vector ranking fused with BM25 (production fuse)."""
    from enrichment.wz_classifier.lexical import default_lexical_index
    from enrichment.wz_classifier.retrieval import CandidateConfig, fuse

    lex = default_lexical_index()
    texts = rlib.doc_texts(dataset)
    out = {}
    for key, (drank, by_code, _) in cands.rankings(dataset, doc_s, "mix").items():
        vector = [(c, by_code.get(c, 0.0)) for c in drank[:50]]
        fused = fuse(vector, lex.rank(texts[key], 50), CandidateConfig(
            mode="hybrid", lexical_weight=weight), 30)
        out[key] = [c for c, _ in fused]
    return out


def part1() -> None:
    """In-memory configurations."""
    print("| config | " + " | ".join(f"g@{k} | mm@{k} | mo@{k} | mx@{k}" for k in KS) + " |")
    print("|---" * (1 + 4 * len(KS)) + "|")
    both = ("golden", "multi")

    def doc_only(doc_s):
        return {ds: {k: v[0] for k, v in cands.rankings(ds, doc_s, "mix").items()} for ds in both}
    print(row("cosine (baseline)", doc_only("off")))
    print(row("hybrid w0.2 (official)", {ds: hybrid(ds, "off", 0.2) for ds in both}))
    base = doc_only("off")
    print(row("cap 4 per division", {ds: {k: divers(v, 4) for k, v in base[ds].items()}
                                       for ds in both}))
    print(row("snippets: 0.5 official + 0.5 snippet max", doc_only("mix")))
    print(row("snippets + hybrid w0.2", {ds: hybrid(ds, "mix", 0.2) for ds in both}))
    for prompt in ("v1", "v2"):
        for label, strategy, n_doc, per_area in (("areas only (HyDE)", "areas_only", 0, 1),
                                                 ("rr doc/areas", "rr", 0, 1),
                                                 ("areas x2 then doc", "areas_then_doc", 0, 2)):
            lists = {}
            for ds in both:
                lists[ds] = {}
                for key, (drank, by_code, aranks) in cands.rankings(ds, "mix", "mix", prompt).items():
                    if strategy == "areas_only":
                        first = aranks[0] if aranks else drank
                        chosen = cands.merge(first, aranks[1:], "rr", 30)
                    else:
                        chosen = cands.merge(drank, aranks, strategy, 30, n_doc, per_area)
                    lists[ds][key] = chosen
            print(row(f"extraction {prompt}: {label}", lists))


def part2() -> None:
    """lab.offered of the files used end to end."""
    files = sorted({p.stem.rsplit("_", 1)[0] for p in rlib.CANDS.glob("*_golden.json")})
    print("\n| file | k | golden | multi main | multi others | other division |")
    print("|---|---|---|---|---|---|")
    for name in files:
        sizes = [len(v) for v in rlib.lab.load_candidates(name, "golden").values()]
        k = int(np.max(sizes)) if name != "baseline" else 10
        g = rlib.lab.offered(name, "golden", "dev", k)
        m = rlib.lab.offered(name, "multi", "dev", k)
        print(f"| {name} | {k} | {g['main']:.1%} | {m['main']:.0%} | {m['others']:.1%} "
              f"(n {m['others_n']}) | {m['xdiv']:.0%} (n {m['xdiv_n']}) |")


if __name__ == "__main__":
    part1()
    part2()
