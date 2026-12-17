"""Rank of the gold codes in the plain cosine order, per dataset.

    cd research/wz2025/retrieval && python work/analyze_ranks.py

Historical: needs the document vectors or embedding caches (`*.npz`, `*.pkl`),
which are not shipped. Kept as the record of how the published numbers were
produced.
"""
import sys

sys.path.insert(0, "..")
sys.path.insert(0, ".")

import numpy as np
import rlib

idx = rlib.index()
codes = [str(c) for c in idx.codes]
for ds in ("golden", "multi"):
    vecs = rlib.doc_vectors(ds)
    its = [i for i in rlib.items(ds) if i.gold]
    main_ranks, other_ranks = [], []
    for it in its:
        s = idx.matrix @ vecs[it.key]
        order = [codes[j] for j in np.argsort(-s)]
        pos = {c: r + 1 for r, c in enumerate(order)}
        main_ranks.append(pos.get(it.gold[0], 999))
        for c in dict.fromkeys(it.gold[1:]):
            other_ranks.append((pos.get(c, 999), c[:2] != it.gold[0][:2], c))
    mr = np.array(main_ranks)
    print(ds, "main rank <=k:", {k: round(float((mr <= k).mean()), 3) for k in (1, 3, 5, 10, 15, 20, 30, 50, 100)})
    if other_ranks:
        orr = np.array([r for r, _, _ in other_ranks])
        print(ds, "others rank <=k:", {k: round(float((orr <= k).mean()), 3) for k in (5, 10, 15, 20, 30, 50, 100)})
        print("missed@10:", sorted([(r, x, c) for r, x, c in other_ranks if r > 10]))
