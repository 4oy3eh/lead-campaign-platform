"""Division-diverse candidate lists against plain cosine and hybrid (free).

    cd research/wz2025/retrieval && python work/exp_divers.py

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
import sys

sys.path.insert(0, ".")

import numpy as np
import rlib
from enrichment.wz_classifier.lexical import default_lexical_index
from enrichment.wz_classifier.retrieval import CandidateConfig, fuse

idx = rlib.index()
codes = [str(c) for c in idx.codes]
lex = default_lexical_index()
data = {}
for ds in ("golden", "multi"):
    vecs = rlib.doc_vectors(ds)
    texts = rlib.doc_texts(ds)
    keys = [i.key for i in rlib.items(ds)]
    data[ds] = {}
    for k in keys:
        s = idx.matrix @ vecs[k]
        order = np.argsort(-s)
        data[ds][k] = ([(codes[j], float(s[j])) for j in order[:100]], lex.rank(texts[k], 50))


def gen(fn):
    """Apply a list builder to every document of both datasets."""
    return {ds: {k: fn(v, lexical) for k, (v, lexical) in d.items()} for ds, d in data.items()}


def cos(v, lexical):
    """Plain cosine order."""
    return [c for c, _ in v]


def hyb(w):
    """Hybrid (cosine + BM25 via RRF) with lexical weight *w*."""
    def f(v, lexical):
        config = CandidateConfig(mode="hybrid", lexical_weight=w)
        return [c for c, _ in fuse(v[:50], lexical, config, 30)]
    return f


def cap(level, c, base=cos):
    """At most *c* codes per prefix of length *level*, the rest appended."""
    def f(v, lexical):
        out, cnt, rest = [], {}, []
        for code in base(v, lexical):
            g = code[:level]
            if cnt.get(g, 0) < c:
                out.append(code)
                cnt[g] = cnt.get(g, 0) + 1
            else:
                rest.append(code)
        return out + rest
    return f


def topn_plus_div(n, base=cos):
    """Top n, then the best code of each new division in cosine order, then the rest."""
    def f(v, lexical):
        b = base(v, lexical)
        out = b[:n]
        divs = {c[:2] for c in out}
        rest = []
        for code in b[n:]:
            if code[:2] not in divs:
                out.append(code)
                divs.add(code[:2])
            else:
                rest.append(code)
        return out + rest
    return f


def show(name, fn):
    """Print one recall row."""
    c = gen(fn)
    print(rlib.recall_line(name, c["golden"], c["multi"]))


show("cosine", cos)
for w in (0.1, 0.2, 0.3, 0.5):
    show(f"hybrid w{w}", hyb(w))
for c in (2, 3, 4):
    show(f"cap div {c}", cap(2, c))
for c in (2, 3):
    show(f"cap grp {c}", cap(4, c))
for n in (5, 6, 7, 8):
    show(f"top{n}+newdiv", topn_plus_div(n))
for n in (6, 8):
    show(f"hyb.2 top{n}+newdiv", topn_plus_div(n, hyb(0.2)))
show("hyb.2 cap div 3", cap(2, 3, hyb(0.2)))
