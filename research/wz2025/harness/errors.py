"""List a variant's errors on one split, to read what went wrong.

    python research/wz2025/harness/errors.py VARIANT multi dev [--kind fp|miss|main] [--text 800]
    python research/wz2025/harness/errors.py VARIANT golden dev [--text 800]

multi: every site with an error, the consensus activities (code, title,
quote) and the variant's codes. MAIN = wrong main code, FP = a secondary
code the consensus lacks, MISS = a consensus activity the variant did not
give. Each code says where it stood among the variant's candidates:
``#3`` (rank 3), ``pool2`` (second pool) or ``not offered``.
golden: the wrong primary codes with the reference code.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lab  # noqa: E402 - imported after the sys.path setup above

SPEC_DIRS = ("variants", "retrieval/variants", "rounds")


def find_spec(name: str) -> lab.Variant:
    """The spec of a variant name, from any folder agents keep specs in."""
    for folder in SPEC_DIRS:
        for path in (lab.LAB / folder).rglob("*.json"):
            try:
                if json.loads(path.read_text("utf-8")).get("name") == name:
                    return lab.Variant.load(path)
            except (ValueError, KeyError, TypeError):
                continue
    raise SystemExit(f"no spec named {name!r} under {', '.join(SPEC_DIRS)}")


def place(code: str, ranked: list[list]) -> str:
    """Where a code stood among the candidates the judge saw."""
    for rank, (cand, score) in enumerate(ranked, 1):
        if cand == code:
            return "pool2" if score < 0 else f"#{rank}"
    return "not offered"


def titled(code: str) -> str:
    """A code with its WZ title."""
    from shared.wz_taxonomy import get_node

    node = get_node(code)
    return f"{code} {node.title[:70] if node else '?'}"


def multi_errors(variant: lab.Variant, split: str, kind: str | None, text: int) -> None:
    """Print the sites with a wrong main code, a false or a missed activity."""
    answers = lab.load_results(variant.name, "multi", split)
    cands = lab.load_candidates(variant.candidates, "multi")
    rows = {json.loads(line)["website"]: json.loads(line) for line in
            (lab.DATA / "multi" / "consensus.jsonl").read_text("utf-8").splitlines()
            if line.strip()}
    totals = {"main": 0, "fp": 0, "miss": 0}
    for item in lab.load_items("multi", split):
        if not item.gold or item.key not in answers:
            continue
        ours = answers[item.key]["codes"]
        ranked = cands.get(item.key, [])[:variant.top_k]
        wrong = {"main": not ours or ours[0] != item.gold[0],
                 "fp": [c for c in ours[1:] if c not in item.gold],
                 "miss": [c for c in dict.fromkeys(item.gold[1:]) if c not in ours]}
        totals["main"] += wrong["main"]
        totals["fp"] += len(wrong["fp"])
        totals["miss"] += len(wrong["miss"])
        if not (wrong[kind] if kind else any(wrong.values())):
            continue
        flags = " ".join(k.upper() for k in ("main", "fp", "miss") if wrong[k])
        print(f"\n=== {item.key}  [{flags}]")
        for act in rows[item.key]["activities"]:
            mark = "main" if act.get("main") else "side"
            # The shipped consensus has no "evidence" (site quotes are not shipped).
            quote = f" | \"{act['evidence'][:110]}\"" if act.get("evidence") else ""
            print(f"  gold {mark}: {titled(act['code'])} [{place(act['code'], ranked)}]"
                  f"\n             {act['activity']}{quote}")
        for pos, code in enumerate(ours):
            verdict = ("ok" if code in item.gold else "FP") if pos else (
                "main ok" if not wrong["main"] else "MAIN WRONG")
            print(f"  ours {pos}: {titled(code)} [{place(code, ranked)}] {verdict}")
        if rows[item.key].get("note"):
            print(f"  note: {rows[item.key]['note'][:200]}")
        if text:
            print("  text: " + " ".join(item.text.split())[:text])
    print(f"\n{variant.name} multi/{split}: wrong main {totals['main']}, "
          f"false secondary {totals['fp']}, missed activities {totals['miss']}")


def golden_errors(variant: lab.Variant, split: str, text: int) -> None:
    """Print the documents with a wrong primary code."""
    answers = lab.load_results(variant.name, "golden", split)
    cands = lab.load_candidates(variant.candidates, "golden")
    wrong = 0
    for item in lab.load_items("golden", split):
        ours = answers.get(item.key, {}).get("codes") or []
        if item.key not in answers or (ours and ours[0] == item.gold[0]):
            continue
        wrong += 1
        ranked = cands.get(item.key, [])[:variant.top_k]
        print(f"\n=== {item.key}\n  gold: {titled(item.gold[0])} [{place(item.gold[0], ranked)}]"
              f"\n  ours: {titled(ours[0]) if ours else 'KEINER'}"
              f"{' + ' + ', '.join(ours[1:]) if ours[1:] else ''}")
        if text:
            print("  text: " + " ".join(item.text.split())[:text])
    print(f"\n{variant.name} golden/{split}: {wrong} wrong primary codes")


def main() -> None:
    """Parse the arguments and print the errors."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant")
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=("dev",))
    parser.add_argument("--kind", choices=("main", "fp", "miss"))
    parser.add_argument("--text", type=int, default=0, help="print N characters of the text")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    variant = find_spec(args.variant)
    if args.dataset == "multi":
        multi_errors(variant, args.split, args.kind, args.text)
    else:
        golden_errors(variant, args.split, args.text)


if __name__ == "__main__":
    main()
