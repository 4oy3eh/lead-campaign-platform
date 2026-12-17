"""List L1 (section) errors of a variant on dev, with gold rank among candidates."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab
from anal import section
from shared.wz_taxonomy import get_node

variant, dataset = sys.argv[1], sys.argv[2]
res = lab.load_results(variant, dataset, "dev")
items = {i.key: i for i in lab.load_items(dataset, "dev") if i.gold}
cand = lab.load_candidates("r_snip10", dataset)
for k, a in res.items():
    if k not in items:
        continue
    g = items[k].gold[0]
    o = a["codes"][0] if a["codes"] else None
    if section(g) != section(o):
        top = [c for c, _ in cand.get(k, [])[:10]]
        rank = top.index(g) + 1 if g in top else "-"
        print(f"{section(g)}->{section(o)} {k[:45]:45} gold {g} #{rank} {get_node(g).title[:40]} | ours {o} {get_node(o).title[:40] if o else ''}")
