"""run_pools.py with short "Abgrenzung" notes attached to candidate entries.

    python research/wz2025/rounds/r1/C/run_c.py SPEC DATASET dev --agent r1-C --notes research/wz2025/rounds/r1/C/notes.json
    python research/wz2025/rounds/r1/C/run_c.py SPEC DATASET dev --agent r1-C --notes NOTES --single   # one list (harness/run.py)

The notes file maps a code or a code prefix ("94.99", "47") to one sentence
that separates the code from its neighbours. Each candidate entry gets the
note of its most specific matching key as an extra line "Abgrenzung: ...".
Production: a static dict next to the code descriptions; still one judge
call per document. Nothing else changes (ledger, budget, results: lab.run).

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB = HERE.parents[2]
sys.path.insert(0, str(LAB / "harness"))
sys.path.insert(0, str(LAB / "retrieval"))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import judge  # noqa: E402 - imported after the sys.path setup above

HEADER = re.compile(r"^## \d+\. (\d\d\.\d\d\.\d) — ")


def note_for(code: str, notes: dict[str, str]) -> str | None:
    """The note of the longest key that is a prefix of the code."""
    keys = [k for k in notes if code.startswith(k)]
    return notes[max(keys, key=len)] if keys else None


def install_notes(notes: dict[str, str]) -> None:
    """Wrap judge.format_candidates so each entry carries its note."""
    original = judge.format_candidates

    def with_notes(candidates, detailed=0):
        out, current = [], None
        for line in original(candidates, detailed).split("\n"):
            match = HEADER.match(line)
            if match or line == "":
                if current and (note := note_for(current, notes)):
                    out.append(f"Abgrenzung: {note}")
                current = match.group(1) if match else None
            out.append(line)
        if current and (note := note_for(current, notes)):
            out.append(f"Abgrenzung: {note}")
        return "\n".join(out)

    judge.format_candidates = with_notes


def main() -> None:
    """Parse like run_pools.py, patch, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=lab.SPLITS)  # orchestrator copy: test allowed (lab.run checks the agent)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--notes", type=Path, required=True)
    parser.add_argument("--single", action="store_true", help="one candidate list, no pools")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=1.0)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--show", help="print the candidate block of this key and exit")
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    install_notes(json.loads(args.notes.read_text("utf-8")))
    if not args.single:
        import run_pools
        run_pools.install_pools()
    if args.show:
        from enrichment.wz_classifier.index import Candidate
        from shared.wz_taxonomy import get_node
        cands = lab.load_candidates(variant.candidates, args.dataset)[args.show][:variant.top_k]
        print(judge.format_candidates([Candidate(c, get_node(c).title, float(s))
                                       for c, s in cands if get_node(c)]))
        return
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
