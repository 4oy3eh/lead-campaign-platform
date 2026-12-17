"""Free analysis of existing multi results: where do the false secondaries sit?

    python research/wz2025/rounds/r1/B/analyze.py VARIANT [VARIANT ...] [--split dev]

Per variant: secondaries per site (distribution), precision by position
(1st, 2nd, 3rd secondary), by division (same 2-digit division as our primary
or not) and by group (same 3-digit group), plus a truncation simulation of
max_secondary 0/1/2 (keep the first N secondaries).
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness"))
import lab


def f1(found: int, others: int, ok: int, sec: int) -> tuple[float, float, float]:
    """Recall, precision and F1 from counts."""
    recall = found / max(others, 1)
    precision = ok / max(sec, 1)
    return recall, precision, 2 * recall * precision / max(recall + precision, 1e-9)


def simulate(items: list, answers: dict, keep) -> tuple[float, float, float, float]:
    """Metrics when each answer's secondaries are filtered by ``keep``."""
    found = others = ok = sec = codes = 0
    for item in items:
        ours = answers[item.key]["codes"]
        kept = [ours[0]] + [c for i, c in enumerate(ours[1:]) if keep(i, c, ours)] if ours else []
        codes += len(kept)
        for code in dict.fromkeys(item.gold[1:]):
            others += 1
            found += code in kept
        for extra in kept[1:]:
            sec += 1
            ok += extra in item.gold
    recall, precision, score = f1(found, others, ok, sec)
    return recall, precision, score, codes / max(len(items), 1)


def report(variant: str, split: str) -> None:
    """Print the breakdown of one variant."""
    answers = lab.load_results(variant, "multi", split)
    items = [i for i in lab.load_items("multi", split) if i.gold and i.key in answers]
    dist = Counter(len(answers[i.key]["codes"][1:]) for i in items)
    gold_dist = Counter(len(dict.fromkeys(i.gold[1:])) for i in items)
    pos = Counter()
    pos_ok = Counter()
    for item in items:
        ours = answers[item.key]["codes"]
        for index, code in enumerate(ours[1:]):
            same_div = code[:2] == ours[0][:2]
            same_grp = code[:4] == ours[0][:4]
            for key in (f"pos{index + 1}", "same_div" if same_div else "other_div",
                        "same_grp" if same_grp else "other_grp"):
                pos[key] += 1
                pos_ok[key] += code in item.gold
    gold_same = sum(1 for i in items for c in dict.fromkeys(i.gold[1:]) if c[:2] == i.gold[0][:2])
    gold_all = sum(len(dict.fromkeys(i.gold[1:])) for i in items)
    print(f"\n== {variant} multi/{split}: n {len(items)}")
    print("  secondaries per site, ours:", dict(sorted(dist.items())),
          "| gold further activities:", dict(sorted(gold_dist.items())))
    print(f"  gold further activities in the main's division: {gold_same}/{gold_all}")
    for key in ("pos1", "pos2", "pos3", "same_div", "other_div", "same_grp", "other_grp"):
        if pos[key]:
            print(f"  {key:9} {pos_ok[key]:3}/{pos[key]:3} = {pos_ok[key] / pos[key]:.0%}")
    for cap in (0, 1, 2, 3):
        r, p, s, c = simulate(items, answers, lambda i, code, ours, cap=cap: i < cap)
        print(f"  cap {cap}: found {r:.0%} prec {p:.0%} F1 {s:.1%} codes {c:.2f}")
    r, p, s, c = simulate(items, answers, lambda i, code, ours: code[:2] != ours[0][:2])
    print(f"  drop same-division secondaries: found {r:.0%} prec {p:.0%} F1 {s:.1%} codes {c:.2f}")
    r, p, s, c = simulate(items, answers, lambda i, code, ours: code[:4] != ours[0][:4])
    print(f"  drop same-group secondaries:    found {r:.0%} prec {p:.0%} F1 {s:.1%} codes {c:.2f}")


def main() -> None:
    """Parse the arguments and report each variant."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variants", nargs="+")
    parser.add_argument("--split", default="dev")
    args = parser.parse_args()
    for variant in args.variants:
        report(variant, args.split)


if __name__ == "__main__":
    main()
