"""Free: guideline-based secondary filters keyed on the primary, on stored results.

    python research/wz2025/rounds/lr2/S/sim_rules.py [VARIANT ...] [--rules a,b] [--flips RULE]
        [--split dev|test]   # test: orchestrator only

Applies each filter to the stored multi dev codes of every 2.5-lite variant
(or the given ones) and prints the F1 change per variant, so a rule is judged
on many prompts at once, not on one. The primary never changes.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above

LITE = ["ret25_snip10", "lite25_v3", "lr1_Q_k1", "lr1_Q_k1m", "lr1_Q_k1p", "lr1_Q_k2",
        "lr1_Q_k1nw", "lr1_P_r94", "lr1_P_sec", "lr1_P_org", "lr1_P_first", "lr1_P_grp",
        "r1_B_lite_secq_m", "r2_E_n94b", "lr2_S_ang", "lr2_S_angp"]


def drop(rule: str, primary: str, code: str) -> bool:
    """True if *rule* removes secondary *code* given *primary*."""
    p2, c2 = primary[:2], code[:2]
    if rule == "assoc":      # association: member services are not coded; academy (85) is
        return p2 == "94" and c2 != "85"
    if rule == "assoc2":     # association: keep only a public academy (85.59, 85.40; rule 4)
        return p2 == "94" and code[:5] not in ("85.59", "85.40")
    if rule == "club":       # sports club / federation: training and youth for own members
        return primary[:4] == "93.1" and (code[:5] == "85.51" or c2 == "94")
    if rule == "all2":
        return any(drop(r, primary, code)
                   for r in ("assoc2", "club", "shop", "hotel", "resto", "school"))
    if rule == "assoc94":    # only a second 94 code at an association
        return p2 == "94" and c2 == "94"
    if rule == "shop":       # one shop, one retail code (GUIDELINE rule 2)
        return p2 == "47" and c2 == "47"
    if rule == "hotel":      # one house: restaurant, bar, spa, leisure of a hotel
        return p2 == "55" and (c2 in ("56", "93") or code[:4] == "96.2")
    if rule == "resto":      # a restaurant's own bar
        return primary[:4] == "56.1" and code[:4] == "56.3"
    if rule == "school":     # a school's AGs, Ganztag, trips for its own pupils
        return primary[:4] in ("85.2", "85.3") and (code[:4] in ("85.5", "88.9") or c2 == "93")
    if rule == "all":
        return any(drop(r, primary, code) for r in ("assoc", "shop", "hotel", "resto", "school"))
    raise SystemExit(f"unknown rule {rule}")


def score(rows: list[tuple[list[str], list[str]]], rule: str | None) -> tuple:
    """found / others / ok / sec summed over (gold, ours) pairs, after *rule*."""
    found = others = ok = sec = 0
    for gold, codes in rows:
        if codes and rule:
            codes = [codes[0]] + [c for c in codes[1:] if not drop(rule, codes[0], c)]
        gold_others = list(dict.fromkeys(gold[1:]))
        found += sum(c in codes for c in gold_others)
        others += len(gold_others)
        ok += sum(c in gold for c in codes[1:])
        sec += max(len(codes) - 1, 0)
    return found, others, ok, sec


def f1(counts: tuple) -> float:
    """F1 of found/others and ok/sec."""
    found, others, ok, sec = counts
    rec, prec = found / max(others, 1), ok / max(sec, 1)
    return 2 * rec * prec / max(rec + prec, 1e-9)


def main() -> None:
    """One line per variant: base F1 and the change per rule."""
    args = sys.argv[1:]
    rules = ["assoc", "assoc2", "club", "shop", "hotel", "resto", "school", "all", "all2"]
    flip, split = None, "dev"
    if "--split" in args:
        i = args.index("--split")
        split = args[i + 1]
        del args[i:i + 2]
    if "--rules" in args:
        i = args.index("--rules")
        rules = args[i + 1].split(",")
        del args[i:i + 2]
    if "--flips" in args:
        i = args.index("--flips")
        flip = args[i + 1]
        del args[i:i + 2]
    items = [i for i in lab.load_items("multi", split) if i.gold]
    print(f"{'variant':20} {'F1':>6} " + " ".join(f"{r:>8}" for r in rules))
    for name in args or LITE:
        res = lab.load_results(name, "multi", split)
        rows = [(i.gold, list(res.get(i.key, {}).get("codes") or [])) for i in items]
        base = f1(score(rows, None))
        print(f"{name:20} {base:6.1%} " +
              " ".join(f"{f1(score(rows, r)) - base:+8.1%}" for r in rules))
        if flip:
            for gold, codes in rows:
                for c in codes[1:]:
                    if drop(flip, codes[0], c):
                        print(f"    {'RIGHT' if c in gold else 'fp   '} {codes[0]} -> {c}")


if __name__ == "__main__":
    main()
