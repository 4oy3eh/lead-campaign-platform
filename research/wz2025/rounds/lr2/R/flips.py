"""Free: per-document main-code flips of a variant against a base (dev), with
the route blocks each document got, and a per-block tally.

    python research/wz2025/rounds/lr2/R/flips.py VARIANT [BASE] [--blocks FILE]
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above

args = [a for a in sys.argv[1:] if not a.startswith("--")]
blocks_path = sys.argv[sys.argv.index("--blocks") + 1] if "--blocks" in sys.argv else None
if blocks_path:
    args.remove(blocks_path)
variant = args[0]
base = args[1] if len(args) > 1 else "lr1_Q_k1m"
blocks = json.loads(Path(blocks_path).read_text("utf-8")) if blocks_path else {}
sys.path.insert(0, str(HERE))
from run_r import route  # noqa: E402 - imported after the sys.path setup above


def main_of(row):
    return row["codes"][0] if row and row.get("codes") else None


for ds in lab.DATASETS:
    items = {i.key: i for i in lab.load_items(ds, "dev") if i.gold}
    cands = lab.load_candidates("r_snip10", ds)
    var, ref = lab.load_results(variant, ds, "dev"), lab.load_results(base, ds, "dev")
    tally: dict[str, list[int]] = {}
    print(f"== {ds}: {variant} vs {base}")
    for key, item in items.items():
        codes = [c for c, _ in cands.get(key, [])[:10]]
        names = [n for n, b in blocks.items() if route(b["route"], codes)] or ["-"]
        gold, a, b = item.gold[0], main_of(var.get(key)), main_of(ref.get(key))
        tag = "+".join(names)
        t = tally.setdefault(tag, [0, 0, 0, 0])
        t[0] += 1
        t[3] += a != b
        if a == b:
            continue
        sign = "+" if a == gold else "-" if b == gold else "~"
        t[1] += sign == "+"
        t[2] += sign == "-"
        print(f" {sign} [{tag}] {key[:46]:46} gold {gold} | {variant[-8:]} {a} | base {b}")
    for tag, (n, win, loss, moved) in sorted(tally.items()):
        print(f"   block {tag:6} docs {n:3} moved {moved:2} +{win}/-{loss}")
