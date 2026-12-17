"""Free post-processing simulations on Q's raw multi logs.

    python research/wz2025/rounds/lr1/Q/post.py VARIANT [...]

Rules: floor (all / >=mittel); 'no94sec' drops secondary 94.x codes when the
primary is 94.x; 'assoc0' drops every secondary when the primary is 94.x.

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from sim import codes_of, f1, site_counts  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import judge  # noqa: E402 - imported after the sys.path setup above

items = [i for i in lab.load_items("multi", "dev") if i.gold]
for name in sys.argv[1:]:
    raw = {}
    for line in (HERE / "raw" / f"{name}_multi.jsonl").read_text("utf-8").splitlines():
        row = json.loads(line)
        raw[row["key"]] = judge.parse_json_object(row["raw"] or "") or {}
    for floor in (0, 1):
        for rule in ("none", "no94sec", "assoc0"):
            rows = []
            for i in items:
                codes = codes_of(raw.get(i.key, {}), floor)
                if codes and codes[0].startswith("94"):
                    if rule == "no94sec":
                        codes = [codes[0]] + [c for c in codes[1:] if not c.startswith("94")]
                    elif rule == "assoc0":
                        codes = codes[:1]
                rows.append(site_counts(i.gold, codes))
            found, others, ok, sec = (sum(r[k] for r in rows) for k in range(4))
            print(f"{name:12} floor {floor} {rule:8} found {found/others:4.0%} prec {ok/max(sec,1):4.0%}"
                  f" F1 {f1(rows):5.1%} sec/site {sec/len(items):.2f}")
