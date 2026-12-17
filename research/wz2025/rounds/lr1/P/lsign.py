"""Free: paired sign test per WZ level (golden primary and multi main), A against B, dev.

    python research/wz2025/rounds/lr1/P/lsign.py A B
"""
import sys
from math import comb
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".." / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above


def sign_p(a: int, b: int) -> float:
    n, k = a + b, min(a, b)
    return min(1.0, 2 * sum(comb(n, i) for i in range(k + 1)) / 2 ** n) if n else 1.0


a, b = sys.argv[1], sys.argv[2]
for ds in ("golden", "multi"):
    ra, rb = lab.load_results(a, ds, "dev"), lab.load_results(b, ds, "dev")
    items = [i for i in lab.load_items(ds, "dev") if i.gold and i.key in ra and i.key in rb]
    cells = []
    for lv in range(5):
        only_a = only_b = 0
        for it in items:
            ha = lab.level_hits(it.gold[0], (ra[it.key]["codes"] or [None])[0])[lv]
            hb = lab.level_hits(it.gold[0], (rb[it.key]["codes"] or [None])[0])[lv]
            only_a += ha and not hb
            only_b += hb and not ha
        cells.append(f"L{lv+1} +{only_a}/-{only_b} p={sign_p(only_a, only_b):.2f}")
    print(f"{ds:6} {a} vs {b}: " + "  ".join(cells))
