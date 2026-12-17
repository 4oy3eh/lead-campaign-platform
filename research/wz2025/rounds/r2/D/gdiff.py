"""Golden dev: documents where the variants' primary codes differ (free).

    python research/wz2025/rounds/r2/D/gdiff.py VARIANT [VARIANT ...] [--grep TEXT]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab

names = [a for a in sys.argv[1:] if not a.startswith("--")]
grep = sys.argv[sys.argv.index("--grep") + 1] if "--grep" in sys.argv else None
res = {n: lab.load_results(n, "golden", "dev") for n in names}
for item in lab.load_items("golden", "dev"):
    prim = [(res[n].get(item.key, {}).get("codes") or ["-"])[0] for n in names]
    if grep and grep not in item.key:
        continue
    if grep or len(set(prim)) > 1:
        marks = " ".join(("+" if p == item.gold[0] else "-") + p for p in prim)
        print(f"{item.key[:42]:42} gold {item.gold[0]}  {marks}")
