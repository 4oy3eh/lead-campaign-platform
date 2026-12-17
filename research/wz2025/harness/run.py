"""Judge one variant on one dataset split.

    python research/wz2025/harness/run.py VARIANT_JSON DATASET SPLIT --agent NAME
        [--workers 4] [--max-usd 2.0] [--limit N]

DATASET: golden | multi.  SPLIT: dev | test (orchestrator only) | all.
A rerun answers only what is missing. Every run is recorded in
research/wz2025/ledger.jsonl; the lab refuses to pass research/wz2025/budget.json's cap.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lab


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=lab.SPLITS)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-usd", type=float, default=2.0)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
