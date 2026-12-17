"""Secondary codes gained / lost by a variant against one or two base runs (multi dev).

    python research/wz2025/rounds/r1/A/diff.py VARIANT BASE [BASE2]

Lists TPs the variant lost (present in any base run) and FPs it still makes
or newly makes, with the consensus activity name.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab
from errors import find_spec, place

sys.stdout.reconfigure(encoding="utf-8")
name, bases = sys.argv[1], sys.argv[2:]
variant = find_spec(name)
cands = lab.load_candidates(variant.candidates, "multi")
ans = lab.load_results(name, "multi", "dev")
base_ans = [lab.load_results(b, "multi", "dev") for b in bases]
rows = {json.loads(line)["website"]: json.loads(line) for line in
        (lab.DATA / "multi" / "consensus.jsonl").read_text("utf-8").splitlines() if line.strip()}
for item in lab.load_items("multi", "dev"):
    if not item.gold or item.key not in ans:
        continue
    ranked = cands.get(item.key, [])[:variant.top_k]
    ours = ans[item.key]["codes"]
    acts = {a["code"]: a["activity"][:60] for a in rows[item.key]["activities"]}
    lines = []
    if ours and ours[0] != item.gold[0]:
        lines.append(f"  MAIN {ours[0]} (gold {item.gold[0]}) base: {[b[item.key]['codes'][0] for b in base_ans if item.key in b]}")
    for code in dict.fromkeys(item.gold[1:]):
        hits = sum(code in b.get(item.key, {}).get("codes", [])[1:] for b in base_ans)
        if code not in ours[1:] and hits:
            lines.append(f"  LOST TP {code} [{place(code, ranked)}] in {hits}/{len(bases)} base | {acts[code]}")
        if code in ours[1:] and not hits:
            lines.append(f"  NEW TP  {code} [{place(code, ranked)}] | {acts[code]}")
    for code in ours[1:]:
        if code not in item.gold:
            hits = sum(code in b.get(item.key, {}).get("codes", [])[1:] for b in base_ans)
            lines.append(f"  {'FP kept' if hits else 'FP NEW '} {code} [{place(code, ranked)}] in {hits}/{len(bases)} base")
    if lines:
        print(f"=== {item.key[:70]}  gold main {item.gold[0]}")
        print("\n".join(lines))
