"""Multi dev main-code flips of two variants (free, reads results)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab

a, b = sys.argv[1], sys.argv[2]
ra, rb = lab.load_results(a, "multi", "dev"), lab.load_results(b, "multi", "dev")
na = nb = 0
for item in lab.load_items("multi", "dev"):
    if not item.gold or item.key not in ra or item.key not in rb:
        continue
    gold = item.gold[0]
    ca = (ra[item.key]["codes"] or ["-"])[0]
    cb = (rb[item.key]["codes"] or ["-"])[0]
    if (ca == gold) != (cb == gold):
        tag = "A+" if ca == gold else "B+"
        na += tag == "A+"
        nb += tag == "B+"
        print(f"{tag} {item.key[:48]:48} gold {gold}  A {ca}  B {cb}")
print(f"only A {na}, only B {nb}")
