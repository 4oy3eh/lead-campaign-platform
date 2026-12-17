"""Free: multi dev secondary-code differences of a variant against a base.

    python research/wz2025/rounds/lr2/R/secdiff.py VARIANT [BASE]

Per document whose code set differs: right (+) and false (x) secondaries
of each side; totals of right and false secondaries.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "harness"))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab

variant = sys.argv[1]
base = sys.argv[2] if len(sys.argv) > 2 else "lr1_Q_k1m"
va, vb = lab.load_results(variant, "multi", "dev"), lab.load_results(base, "multi", "dev")
tot = {variant: [0, 0], base: [0, 0]}
for item in lab.load_items("multi", "dev"):
    if not item.gold:
        continue
    gold = set(item.gold)
    a = (va.get(item.key) or {}).get("codes") or []
    b = (vb.get(item.key) or {}).get("codes") or []
    for name, codes in ((variant, a), (base, b)):
        sec = codes[1:]
        tot[name][0] += sum(c in gold for c in sec)
        tot[name][1] += sum(c not in gold for c in sec)
    if a[1:] != b[1:]:
        def fmt(codes):
            return " ".join(("+" if c in gold else "x") + c for c in codes[1:]) or "-"
        print(f"{item.key[:44]:44} gold {' '.join(item.gold)}\n    A {fmt(a)} | B {fmt(b)}")
for name, (right, false) in tot.items():
    print(f"{name}: right secondaries {right}, false {false}")
