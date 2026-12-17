"""run_pools.py with a stricter pool-2 header (r1-A).

    python research/wz2025/rounds/r1/A/run_a.py SPEC DATASET dev --agent r1-A [--header NAME]

Same as research/wz2025/retrieval/run_pools.py (two candidate pools, pool 2 for
secondary codes only), but the text above the pool-2 block is replaced by
the header file ``header_<NAME>.txt`` from this folder. Production cost is
unchanged: one judge call per document, the header is a few lines more.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "harness"))
sys.path.insert(0, str(HERE.parents[2] / "retrieval"))
import lab  # noqa: E402 - imported after the sys.path setup above
import run_pools  # noqa: E402 - imported after the sys.path setup above


def main() -> None:
    """Parse like run_pools.py, swap the pool-2 header, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=("dev",))
    parser.add_argument("--agent", required=True)
    parser.add_argument("--header", required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-usd", type=float, default=1.5)
    args = parser.parse_args()
    header = (HERE / f"header_{args.header}.txt").read_text("utf-8").strip()
    run_pools.POOL2_HEADER = header
    variant = lab.Variant.load(args.variant)
    run_pools.install_pools()
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
