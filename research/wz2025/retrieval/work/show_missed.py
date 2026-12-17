"""Further multi activities the cosine top 10 misses, with their rank.

    cd research/wz2025/retrieval && python work/show_missed.py

Historical: needs the document vectors or embedding caches (`*.npz`, `*.pkl`),
which are not shipped. Kept as the record of how the published numbers were
produced.
"""
import json
import sys

sys.path.insert(0, ".")

import numpy as np
import rlib
from shared.wz_taxonomy import get_node

idx = rlib.index()
codes = [str(c) for c in idx.codes]
vecs = rlib.doc_vectors("multi")
with open(rlib.DATA / "multi" / "consensus.jsonl", encoding="utf-8") as handle:
    cons = {r["website"]: r for r in map(json.loads, handle)}
for it in rlib.items("multi"):
    if not it.gold:
        continue
    s = idx.matrix @ vecs[it.key]
    order = [codes[j] for j in np.argsort(-s)]
    pos = {c: r + 1 for r, c in enumerate(order)}
    miss = [c for c in dict.fromkeys(it.gold[1:]) if pos[c] > 10]
    if not miss:
        continue
    print("==", it.key, "| main", it.gold[0], get_node(it.gold[0]).title, "rank", pos[it.gold[0]])
    for a in cons[it.key]["activities"]:
        c = a.get("code")
        if c in miss:
            print("   MISSED", c, pos[c], get_node(c).title, "|", a["activity"][:90])
