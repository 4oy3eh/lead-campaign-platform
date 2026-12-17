"""Compact per-site comparison of multi dev runs (free, reads results).

    python research/wz2025/rounds/r1/C/compare.py VARIANT [VARIANT ...] [--only-diff]

Per site: gold codes, then per variant its codes with + (in gold) / - (FP),
and the count of TP / FP / miss summed over sites.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Print one block per site with an error in any variant."""
    names = [a for a in sys.argv[1:] if not a.startswith("--")]
    only_diff = "--only-diff" in sys.argv
    answers = {n: lab.load_results(n, "multi", "dev") for n in names}
    totals = {n: [0, 0, 0, 0] for n in names}  # tp, fp, miss, main_ok
    for item in lab.load_items("multi", "dev"):
        if not item.gold:
            continue
        gold = list(dict.fromkeys(item.gold))
        lines, sets = [], []
        for n in names:
            ours = answers[n].get(item.key, {}).get("codes", [])
            sec = ours[1:]
            tp = sum(c in gold for c in sec)
            fp = len(sec) - tp
            miss = sum(c not in ours for c in gold[1:])
            main_ok = bool(ours) and ours[0] == gold[0]
            t = totals[n]
            t[0] += tp
            t[1] += fp
            t[2] += miss
            t[3] += main_ok
            marks = [("M" if main_ok else "m!") + ours[0] if ours else "-"]
            marks += [("+" if c in gold else "-") + c for c in sec]
            sets.append(tuple(ours))
            lines.append(f"   {n[:22]:22} {' '.join(marks)}")
        bad = any(not row.split()[1].startswith("M") or " -" in row for row in lines) or any(
            c not in s for s in sets for c in gold[1:])
        if only_diff and len(set(sets)) == 1:
            continue
        if bad:
            print(f"{item.key[:45]:45} gold {' '.join(gold)}")
            print("\n".join(lines))
    for n, (tp, fp, miss, mok) in totals.items():
        print(f"{n:28} TP {tp:3} FP {fp:3} miss {miss:3} main_ok {mok}")


if __name__ == "__main__":
    main()
