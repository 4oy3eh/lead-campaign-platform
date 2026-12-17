"""Free analysis of a variant's golden/multi main-code errors by WZ section."""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab
from shared.wz_taxonomy import get_node, path


def section(code):
    if not code:
        return "-"
    for c in path(code):
        if get_node(c).level == 1:
            return get_node(c).code
    return "?"


def main(variant, dataset="golden", cands="r_snip10"):
    res = lab.load_results(variant, dataset, "dev")
    items = {i.key: i for i in lab.load_items(dataset, "dev") if i.gold}
    cand = lab.load_candidates(cands, dataset)
    conf = Counter()
    offered = Counter()
    for k, a in res.items():
        if k not in items:
            continue
        g = items[k].gold[0]
        o = a["codes"][0] if a["codes"] else None
        top = [c for c, _ in cand.get(k, [])[:10]]
        if g != o:
            offered["offered" if g in top else "not offered"] += 1
            if section(g) != section(o):
                conf[(section(g), section(o))] += 1
    print(variant, dataset, "wrong L5:", sum(offered.values()), dict(offered))
    print("L1 confusions gold->ours:", sum(conf.values()))
    for (g, o), n in conf.most_common():
        print(f"  {g} -> {o}: {n}")


if __name__ == "__main__":
    main(*sys.argv[1:])
