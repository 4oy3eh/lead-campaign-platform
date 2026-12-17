"""Score other gate policies offline from the raw answers of a gated run.

    python research/wz2025/rounds/r1/B/gate_sim.py VARIANT [--split dev]

Reads raw/<variant>_multi.jsonl (last answer per key) and prints the multi
metrics for each policy of run_b.keep_codes. Free: no model calls.

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run_b  # noqa: E402 - imported after the sys.path setup above
from run_b import judge, lab  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Print one line per policy."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant")
    parser.add_argument("--split", default="dev")
    args = parser.parse_args()
    raw = {}
    for line in (run_b.RAW / f"{args.variant}_multi.jsonl").read_text("utf-8").splitlines():
        row = json.loads(line)
        raw[row["key"]] = judge.parse_json_object(row["raw"] or "")
    items = [i for i in lab.load_items("multi", args.split) if i.gold and i.key in raw]
    flags = Counter()
    for item in items:
        data = raw[item.key]
        flags["count=" + str(data.get("anzahl_geschaefte"))] += 1
        for area in data.get("weitere_bereiche") or []:
            ok = area.get("code") in item.gold
            flags[f"area offer={area.get('eigenes_angebot')} part="
                  f"{area.get('teil_der_haupttaetigkeit')} code={'K' if area.get('code') == 'KEINER' else 'c'}"
                  f" {'right' if ok else 'wrong'}"] += 1
    for key, value in sorted(flags.items()):
        print(f"  {key}: {value}")
    for policy in run_b.POLICIES:
        found = others = ok = sec = codes = 0
        for item in items:
            data = raw[item.key]
            primary = str(data.get("primary_code", ""))
            ours = [primary] + [c for c in dict.fromkeys(run_b.keep_codes(data, policy))
                                if c != primary][:3]
            codes += len(ours)
            for code in dict.fromkeys(item.gold[1:]):
                others += 1
                found += code in ours
            for extra in ours[1:]:
                sec += 1
                ok += extra in item.gold
        recall, precision = found / max(others, 1), ok / max(sec, 1)
        f1 = 2 * recall * precision / max(recall + precision, 1e-9)
        print(f"{policy:7} found {recall:.0%} prec {precision:.0%} F1 {f1:.1%} "
              f"codes {codes / len(items):.2f}")


if __name__ == "__main__":
    main()
