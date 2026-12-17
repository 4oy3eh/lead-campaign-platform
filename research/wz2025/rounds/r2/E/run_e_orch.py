"""Role E's runner: single list + C's candidate notes + B's quote / floor.

    python research/wz2025/rounds/r2/E/run_e.py SPEC DATASET dev --agent r2-E \
        --notes NOTES.json [--sec-quote] [--sec-floor mittel|hoch]

Reuses, unchanged, ``install_notes`` from ``rounds/r1/C/run_c.py`` and
``secondary_quote`` / ``install_logging`` from ``rounds/r1/B/run_b.py``.
Raw answers are logged to ``raw/<variant>_<dataset>.jsonl`` in THIS folder
(``run_b.RAW`` is re-pointed before logging is installed). Still one judge
call per document; the floor is post-processing of the answer.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # do not leave caches in other agents' folders
HERE = Path(__file__).resolve().parent
ROUNDS = HERE.parents[1]
sys.path.insert(0, str(ROUNDS / "r1" / "B"))
sys.path.insert(0, str(ROUNDS / "r1" / "C"))
import run_b  # noqa: E402 - imported after the sys.path setup above
import run_c  # noqa: E402 - imported after the sys.path setup above
from run_b import judge, lab  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Parse, patch, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=lab.SPLITS)  # orchestrator copy
    parser.add_argument("--agent", required=True)
    parser.add_argument("--notes", type=Path)
    parser.add_argument("--sec-quote", action="store_true")
    parser.add_argument("--sec-floor", choices=run_b.LEVELS)
    parser.add_argument("--candidates-of", help="print the candidate block of this key and exit")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=0.4)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    if args.notes:
        run_c.install_notes(json.loads(args.notes.read_text("utf-8")))
    if args.candidates_of:
        from enrichment.wz_classifier.index import Candidate
        from shared.wz_taxonomy import get_node
        cands = lab.load_candidates(variant.candidates, args.dataset)[args.candidates_of]
        print(judge.format_candidates([Candidate(c, get_node(c).title, float(s))
                                       for c, s in cands[:variant.top_k] if get_node(c)]))
        return
    if args.sec_quote:
        base = getattr(judge, "_lab_original_schema", judge.response_schema)
        judge._lab_original_schema = run_b.secondary_quote(base)
    run_b.RAW = HERE / "raw"
    run_b.install_logging(variant.name, args.dataset, None, args.sec_floor)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
