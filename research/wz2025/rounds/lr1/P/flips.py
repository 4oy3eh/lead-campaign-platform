"""Free: per-document main-code flips of A against B (golden primary, multi main), dev.

    python research/wz2025/rounds/lr1/P/flips.py A B [--raw]

Prints documents where exactly one is right at L5, and those where L1 differs
in rightness. With --raw shows A's abschnitt / organisationsart from raw/.

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from confuse import anc  # noqa: E402 - imported after the sys.path setup above


def raw_fields(variant: str, dataset: str) -> dict:
    path = HERE / "raw" / f"{variant}_{dataset}.jsonl"
    out = {}
    if path.exists():
        for line in path.read_text("utf-8").splitlines():
            row = json.loads(line)
            data = json.loads(row["raw"]) if row["raw"] else {}
            out[row["key"]] = " | ".join(str(data.get(f, ""))[:30] for f in
                                         ("organisationsart", "abschnitt", "abteilung")
                                         if f in data)
    return out


a, b = sys.argv[1], sys.argv[2]
for ds in ("golden", "multi"):
    ra, rb = lab.load_results(a, ds, "dev"), lab.load_results(b, ds, "dev")
    raw = raw_fields(a, ds) if "--raw" in sys.argv else {}
    wins = losses = 0
    print(f"== {ds}")
    for it in lab.load_items(ds, "dev"):
        if not it.gold or it.key not in ra or it.key not in rb:
            continue
        g = it.gold[0]
        ca = (ra[it.key]["codes"] or ["-"])[0]
        cb = (rb[it.key]["codes"] or ["-"])[0]
        a5, b5 = ca == g, cb == g
        a1, b1 = anc(ca, 1) == anc(g, 1), anc(cb, 1) == anc(g, 1)
        if a5 != b5 or a1 != b1:
            tag = ("A+" if a5 else "B+") if a5 != b5 else ("a1" if a1 else "b1")
            wins += a5 and not b5
            losses += b5 and not a5
            print(f"{tag} {it.key[:44]:44} gold {g} A {ca} B {cb} {raw.get(it.key, '')}")
    print(f"   L5 only A {wins}, only B {losses}")
