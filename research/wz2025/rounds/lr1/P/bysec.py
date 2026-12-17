"""Free: L1 and L5 hits per gold Abschnitt for several variants (golden + multi main, dev).

    python research/wz2025/rounds/lr1/P/bysec.py VARIANT [VARIANT ...]
"""
import sys
from collections import defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from confuse import anc  # noqa: E402 - imported after the sys.path setup above

names = sys.argv[1:]
for ds in ("golden", "multi"):
    items = [i for i in lab.load_items(ds, "dev") if i.gold]
    res = {n: lab.load_results(n, ds, "dev") for n in names}
    table = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    count = defaultdict(int)
    for it in items:
        sec = anc(it.gold[0], 1)
        count[sec] += 1
        for n in names:
            ours = (res[n].get(it.key, {}).get("codes") or [None])[0]
            table[sec][n][0] += anc(ours, 1) == sec
            table[sec][n][1] += ours == it.gold[0]
    print(f"== {ds} dev  (L1 hits / L5 hits per gold section)")
    print(f"{'sec':4} {'n':>3} " + " ".join(f"{n[:22]:>22}" for n in names))
    for sec in sorted(count):
        print(f"{sec:4} {count[sec]:>3} " + " ".join(
            f"{table[sec][n][0]:>10} / {table[sec][n][1]:<9}" for n in names))
