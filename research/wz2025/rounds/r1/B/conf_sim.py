"""Score a secondary self-confidence filter offline from logged raw answers.

    python research/wz2025/rounds/r1/B/conf_sim.py VARIANT [--split dev]

Reads raw/<variant>_multi.jsonl (V3 / default answer format) and prints the
multi metrics when only secondaries at or above a self-confidence level are
kept. Free: no model calls.

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run_b  # noqa: E402 - imported after the sys.path setup above
from run_b import judge, lab  # noqa: E402 - imported after the sys.path setup above

LEVELS = {"niedrig": 0, "mittel": 1, "hoch": 2}


def secondaries(data: dict, floor: int) -> list[str]:
    """Secondary codes whose self-confidence is at least *floor*."""
    primary = str(data.get("primary_code", ""))
    kept = []
    for entry in data.get("secondary_codes") or []:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("code", ""))
        if code and code != primary and code not in kept and \
                LEVELS.get(entry.get("confidence"), 0) >= floor:
            kept.append(code)
    return kept[:3]


def main() -> None:
    """Print one line per confidence floor."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant")
    parser.add_argument("--split", default="dev")
    args = parser.parse_args()
    raw = {}
    for line in (run_b.RAW / f"{args.variant}_multi.jsonl").read_text("utf-8").splitlines():
        row = json.loads(line)
        raw[row["key"]] = judge.parse_json_object(row["raw"] or "")
    items = [i for i in lab.load_items("multi", args.split) if i.gold and i.key in raw]
    for name, floor in (("all", 0), (">=mittel", 1), ("hoch", 2)):
        found = others = ok = sec = codes = 0
        for item in items:
            data = raw[item.key]
            ours = [str(data.get("primary_code", ""))] + secondaries(data, floor)
            codes += len(ours)
            for code in dict.fromkeys(item.gold[1:]):
                others += 1
                found += code in ours
            for extra in ours[1:]:
                sec += 1
                ok += extra in item.gold
        recall, precision = found / max(others, 1), ok / max(sec, 1)
        f1 = 2 * recall * precision / max(recall + precision, 1e-9)
        print(f"{name:9} found {recall:.0%} prec {precision:.0%} F1 {f1:.1%} "
              f"codes {codes / len(items):.2f}  (n {len(items)})")


if __name__ == "__main__":
    main()
