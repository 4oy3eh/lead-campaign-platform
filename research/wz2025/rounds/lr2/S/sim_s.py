"""Free post-processing simulations of lite's secondaries on raw logs.

    python research/wz2025/rounds/lr2/S/sim_s.py RAW.jsonl [...] [--flips RULE]

For each raw log (multi dev answers, run_q.py format) and each rule, the
multi dev found / precision / F1 and codes per site. Every rule keeps the
primary, so golden is unchanged. ``--flips RULE`` lists the secondary codes
the rule removes (right ones marked) against the floor-mittel base.

Historical: needs the raw model answers in `raw/`, which are not shipped. Kept
as the record of how the published numbers were produced.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
LAB_DIR = HERE.parents[2]
sys.path.insert(0, str(LAB_DIR / "harness"))
sys.path.insert(0, str(HERE))
import lab  # noqa: E402 - imported after the sys.path setup above
from feat import entries, load_raw, section  # noqa: E402 - imported after the sys.path setup above
from shared.wz_taxonomy import all_nodes, get_node, keywords  # noqa: E402 - imported after the sys.path setup above

LV = {"niedrig": 0, "mittel": 1, "hoch": 2}
CANDS = json.loads((LAB_DIR / "data/candidates/r_snip10_multi.json").read_text("utf-8"))


def words(text: str) -> list[str]:
    """Lower-case word tokens of at least 4 letters."""
    return re.findall(r"[a-zäöüß]{4,}", (text or "").lower())


def _df() -> Counter:
    counts: Counter = Counter()
    for node in all_nodes():
        if node.level == 5:
            counts.update({w[:6] for w in words(node.title + " " + node.description)})
    return counts


DF = _df()
COMMON = {s for s, n in DF.items() if n > 40}


def stems(code: str, with_keywords: bool = False) -> set[str]:
    """6-letter stems of the candidate's title and Umfasst text, boilerplate removed."""
    node = get_node(code)
    if node is None:
        return set()
    text = node.title + " " + node.description
    if with_keywords:
        text += " " + " ".join(keywords(code))
    return {w[:6] for w in words(text) if len(w) >= 6} - COMMON


def matches(zitat: str, code: str, with_keywords: bool = False) -> bool:
    """True if a distinctive stem of the candidate occurs inside the quote."""
    z = (zitat or "").lower()
    return any(s in z for s in stems(code, with_keywords))


def rule_keep(name: str, key: str, primary: str, code: str, conf: str, zitat: str) -> bool:
    """Whether rule *name* keeps this secondary (all rules include floor mittel)."""
    if LV.get(conf, 0) < 1:
        return False
    cands = [c for c, _ in CANDS.get(key, [])[:10]]
    if name == "base":
        return True
    if name == "assoc":  # primary 94 -> keep only training (85) secondaries
        return not primary.startswith("94") or code.startswith("85")
    if name == "assoc88":  # ... training or social services
        return not primary.startswith("94") or code[:2] in ("85", "88")
    if name == "match":
        return matches(zitat, code)
    if name == "matchkw":
        return matches(zitat, code, True)
    if name.startswith("span"):  # secondaries only if top-N candidates span >= 2 sections
        top = int(name[4:] or 10)
        return len({section(c) for c in cands[:top]}) >= 2
    if name == "otherdiv":  # only secondaries outside the primary's division, or hoch
        return code[:2] != primary[:2] or conf == "hoch"
    if name.startswith("hoch"):  # only hoch, optionally plus the primary-keyed filters
        from sim_rules import drop
        return conf == "hoch" and (name == "hoch" or not drop("all", primary, code))
    if name in ("trade", "make"):  # floor + all2 + drop mittel F->F (trade) or C->C (make)
        from sim_rules import drop
        if drop("all2", primary, code):
            return False
        div = range(41, 44) if name == "trade" else range(10, 34)
        both = primary[:2].isdigit() and int(primary[:2]) in div and int(code[:2]) in div
        return not (both and conf != "hoch")
    if name.startswith("pp-"):  # floor + one primary-keyed filter of sim_rules.py
        from sim_rules import drop
        return not drop(name[3:], primary, code)
    if name == "assoc+match":
        return rule_keep("assoc", key, primary, code, conf, zitat) and \
            rule_keep("matchkw", key, primary, code, conf, zitat)
    raise SystemExit(f"unknown rule {name}")


RULES = ["base", "assoc", "assoc88", "match", "matchkw", "span3", "span5", "span10",
         "otherdiv", "assoc+match", "pp-assoc", "pp-shop", "pp-hotel", "pp-resto",
         "pp-school", "pp-all", "hoch", "hoch+pp", "pp-all2", "trade", "make"]


def score(raw: dict, items: list, rule: str, flips: list | None = None) -> tuple:
    """found, others, ok, sec counts over the multi dev items."""
    found = others = ok = sec = 0
    for item in items:
        data = raw.get(item.key, {})
        primary = str(data.get("primary_code", ""))
        cands = {c for c, _ in CANDS.get(item.key, [])[:10]}
        ours = [primary] if primary and primary != "KEINER" else []
        for code, conf, zitat in entries(data):
            if code not in cands or len(ours) >= 4 or not ours:
                continue
            if rule_keep(rule, item.key, primary, code, conf, zitat):
                ours.append(code)
            elif flips is not None and rule_keep("base", item.key, primary, code, conf, zitat):
                flips.append((item.key, code, code in item.gold, zitat[:70]))
        gold_others = list(dict.fromkeys(item.gold[1:]))
        found += sum(c in ours for c in gold_others)
        others += len(gold_others)
        ok += sum(c in item.gold for c in ours[1:])
        sec += len(ours) - 1
    return found, others, ok, sec


def main() -> None:
    """Print one line per log and rule."""
    args = sys.argv[1:]
    flip_rule = None
    if "--flips" in args:
        i = args.index("--flips")
        flip_rule = args[i + 1]
        del args[i:i + 2]
    items = [i for i in lab.load_items("multi", "dev") if i.gold]
    for name in args:
        raw = load_raw(name)
        for rule in ([flip_rule] if flip_rule else RULES):
            flips: list = []
            found, others, ok, sec = score(raw, items, rule, flips)
            rec, prec = found / others, ok / max(sec, 1)
            f1 = 2 * rec * prec / max(rec + prec, 1e-9)
            print(f"{Path(name).stem:24} {rule:12} found {rec:4.0%} prec {prec:4.0%} "
                  f"F1 {f1:5.1%}  sec {sec:3} ok {ok:3}")
            if flip_rule:
                for key, code, right, zitat in flips:
                    print(f"   removed {'RIGHT' if right else 'fp   '} {code} {key[:40]} | {zitat}")


if __name__ == "__main__":
    main()
