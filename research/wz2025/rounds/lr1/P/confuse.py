"""Free analysis: where a variant's main code leaves the gold Abschnitt / Abteilung.

    python research/wz2025/rounds/lr1/P/confuse.py VARIANT [--cmp OTHER] [--list]

For golden dev (primary) and multi dev (main code): L1/L2 confusion pairs,
whether the gold code and the gold section were offered, the rank picked,
and (with --cmp) whether OTHER was right at L1 on the same document.
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from shared.wz_taxonomy import get_node, path  # noqa: E402 - imported after the sys.path setup above


def anc(code: str | None, level: int) -> str:
    """The ancestor of *code* at *level* (1 = Abschnitt), or '-'."""
    if not code:
        return "-"
    for c in path(code):
        if get_node(c).level == level:
            return c
    return "-"


def spec_cands(variant: str, dataset: str) -> dict:
    import json
    meta = json.loads((lab.RESULTS / variant / "variant.json").read_text("utf-8"))
    return lab.load_candidates(meta["candidates"], dataset), meta["top_k"]


def analyse(variant: str, dataset: str, other: str | None, show: bool) -> None:
    res = lab.load_results(variant, dataset, "dev")
    oth = lab.load_results(other, dataset, "dev") if other else {}
    cands, k = spec_cands(variant, dataset)
    items = [i for i in lab.load_items(dataset, "dev") if i.gold and i.key in res]
    pairs1, pairs2 = Counter(), Counter()
    rank_pick = Counter()
    stats = Counter()
    for it in items:
        gold = it.gold[0]
        ours = (res[it.key]["codes"] or [None])[0]
        top = [c for c, _ in cands.get(it.key, [])[:k]]
        g1, o1 = anc(gold, 1), anc(ours, 1)
        g2, o2 = anc(gold, 2), anc(ours, 2)
        rank_pick[top.index(ours) + 1 if ours in top else 0] += 1
        sec_offered = any(anc(c, 1) == g1 for c in top)
        div_offered = any(anc(c, 2) == g2 for c in top)
        stats["n"] += 1
        stats["gold_offered"] += gold in top
        if g1 != o1:
            stats["L1_wrong"] += 1
            stats["L1_wrong_sec_offered"] += sec_offered
            stats["L1_wrong_gold_offered"] += gold in top
            pairs1[(g1, o1)] += 1
            if other:
                oc = (oth.get(it.key, {}).get("codes") or [None])[0]
                stats["L1_wrong_other_L1_ok"] += anc(oc, 1) == g1
            if show:
                oc = (oth.get(it.key, {}).get("codes") or [None])[0] if other else ""
                print(f"  L1 {g1}->{o1} {it.key[:45]:45} gold {gold} #{top.index(gold)+1 if gold in top else '-'}"
                      f" ours {ours} #{top.index(ours)+1 if ours in top else '-'} other {oc}")
        elif g2 != o2:
            stats["L2_wrong_L1_ok"] += 1
            stats["L2_wrong_div_offered"] += div_offered
            pairs2[(g2, o2)] += 1
            if show:
                print(f"  L2 {g2}->{o2} {it.key[:45]:45} gold {gold} #{top.index(gold)+1 if gold in top else '-'}"
                      f" ours {ours}")
    print(f"== {variant} {dataset} dev: {dict(stats)}")
    print("   rank picked:", sorted(rank_pick.items()))
    print("   L1 pairs gold->ours:", pairs1.most_common(20))
    print("   L2 pairs (L1 right):", pairs2.most_common(20))


def main() -> None:
    variant = sys.argv[1]
    other = sys.argv[sys.argv.index("--cmp") + 1] if "--cmp" in sys.argv else None
    show = "--list" in sys.argv
    for ds in ("golden", "multi"):
        analyse(variant, ds, other, show)


if __name__ == "__main__":
    main()
