"""Free analysis: main-code errors of a variant on dev, with the paraphrase and
the reference side by side, the gold rank among r_snip10 and Q's `wer` sentence.

    python research/wz2025/rounds/lr2/R/err.py golden|multi [VARIANT] [RAWFILE]

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from shared.wz_taxonomy import get_node  # noqa: E402 - imported after the sys.path setup above

dataset = sys.argv[1]
variant = sys.argv[2] if len(sys.argv) > 2 else "lr1_Q_k1m"
rawfile = Path(sys.argv[3]) if len(sys.argv) > 3 else HERE.parents[1] / "lr1/Q/raw" / f"{variant}_{dataset}.jsonl"
others = ["lr1_Q_k1p", "ret25_snip10"]
res = lab.load_results(variant, dataset, "dev")
oth = {o: lab.load_results(o, dataset, "dev") for o in others}
items = {i.key: i for i in lab.load_items(dataset, "dev") if i.gold}
cand = lab.load_candidates("r_snip10", dataset)
wer = {}
if rawfile.exists():
    for line in rawfile.read_text("utf-8").splitlines():
        row = json.loads(line)
        try:
            wer[row["key"]] = json.loads(row["raw"]).get("wer", "")
        except Exception:  # noqa: BLE001 - a malformed raw answer counts as empty
            pass


def t(code):
    node = get_node(code) if code else None
    return f"{code} {node.title[:38]}" if node else str(code)


def main_of(row):
    return row["codes"][0] if row and row.get("codes") else None


n = 0
for key, row in res.items():
    if key not in items:
        continue
    gold = items[key].gold[0]
    ours = main_of(row)
    if ours == gold:
        continue
    n += 1
    top = [c for c, _ in cand.get(key, [])[:10]]
    rank = top.index(gold) + 1 if gold in top else "-"
    alt = " | ".join(f"{o[:9]}={main_of(oth[o].get(key))}" for o in others)
    print(f"{key[:50]:50} gold {t(gold)} #{rank}\n   ours {t(ours)} | {alt}\n"
          f"   wer: {wer.get(key, '')[:150]}\n   cands: {' '.join(top)}")
print("errors", n)
