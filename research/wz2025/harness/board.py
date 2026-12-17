"""Leaderboard of every variant with results on a split.

    python research/wz2025/harness/board.py [--split dev] [--ref ref31_v4]

golden: primary exact accuracy (and the documents only the variant or only
the reference got right, with an exact sign-test p).  multi: further
activities found (recall), secondary precision, F1, activities in another
division found, main activity exact.  Cost: per document (interactive) and
for the whole base in batch mode.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lab


def print_levels(names: list[str], split: str) -> None:
    """Golden primary and multi main code right per WZ level (L1 Abschnitt .. L5 Unterklasse)."""
    print(f"split {split}: share right at each level\n")
    head = " ".join(f"{lv:>6}" for lv in lab.LEVELS)
    blank = " ".join(f"{'-':>6}" for _ in lab.LEVELS)
    print(f"{'variant':34} {'golden':>6} {head} | {'multi':>5} {head}")
    for name in names:
        g = lab.metrics_golden(name, split)
        m = lab.metrics_multi(name, split)
        if not g["n"] and not m["n"]:
            continue
        gl = " ".join(f"{x:6.1%}" for x in g["levels"]) if g["n"] else blank
        ml = " ".join(f"{x:6.1%}" for x in m["main_levels"]) if m["n"] else blank
        print(f"{name:34} {g['n']:>6} {gl} | {m['n']:>5} {ml}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", default="dev", choices=lab.SPLITS)
    parser.add_argument("--ref", default="ref31_v4")
    parser.add_argument("--levels", action="store_true",
                        help="accuracy per WZ level L1..L5 instead of the main table")
    parser.add_argument("--only", nargs="*", help="variants whose name contains one of these")
    args = parser.parse_args()
    names = sorted(p.name for p in lab.RESULTS.iterdir() if p.is_dir())
    if args.only:
        names = [n for n in names if any(part in n for part in args.only)]
    if args.levels:
        print_levels(names, args.split)
        return
    print(f"split {args.split}; reference {args.ref}; lab spent ${lab.spent_usd():.2f}"
          f" of ${lab.cap_usd():.2f}\n")
    print(f"{'variant':34} {'golden':>8} {'n':>4} {'vs ref':>10} | {'found':>6} "
          f"{'prec':>5} {'F1':>5} {'xdiv':>5} {'main':>5} {'codes':>5} | "
          f"{'$/doc':>8} {'base $':>7}")
    for name in names:
        g = lab.metrics_golden(name, args.split)
        m = lab.metrics_multi(name, args.split)
        if not g["n"] and not m["n"]:
            continue
        pair = ""
        if name != args.ref and g["n"]:
            p = lab.paired_primary(name, args.ref, args.split)
            pair = f"+{p['only_a']}/-{p['only_b']}"
            if p["p_sign"] < 0.05:
                pair += "*"
        cost = g if g["n"] else m
        golden = f"{g['primary']:.1%}" if g["n"] else "-"
        multi = (f"{m['recall']:6.0%} {m['precision']:5.0%} {m['f1']:5.0%} "
                 f"{m['xdiv_recall']:5.0%} {m['main']:5.0%} {m['codes_per_site']:5.2f}"
                 if m["n"] else f"{'-':>6} {'-':>5} {'-':>5} {'-':>5} {'-':>5} {'-':>5}")
        print(f"{name:34} {golden:>8} {g['n']:>4} {pair:>10} | {multi} | "
              f"{cost['usd_per_doc']:8.5f} {cost['base_usd_batch']:7.0f}")
    print("\nvs ref: golden documents only this variant / only the reference got "
          "right; * = sign test p < 0.05")


if __name__ == "__main__":
    main()
