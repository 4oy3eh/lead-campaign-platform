"""run.py with two labelled candidate pools (main decision / further areas).

    python research/wz2025/harness/run_pools.py VARIANT_JSON DATASET SPLIT --agent NAME

The orchestrator's copy of retrieval/run_pools.py: any split (lab.run still
keeps test for the orchestrator).

Candidates whose score is negative in the candidates file form pool 2: the
codes retrieved for the further business areas only. The prompt shows them
under their own heading after pool 1, and the response schema allows them
for secondary codes only (the primary enum is pool 1 + KEINER). Everything
else is lab.run unchanged (ledger, budget, results).

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import judge  # noqa: E402 - imported after the sys.path setup above

POOL2_HEADER = ("# WEITERE KANDIDATEN — nur für Sekundärcodes\n\n"
                "Diese Codes wurden für weitere Geschäftsbereiche gesucht, die die "
                "Website neben der Haupttätigkeit nennen könnte. Sie sind nicht als "
                "Primärcode zulässig. Vergib einen davon nur, wenn die Website den "
                "Bereich ausdrücklich als eigenes Angebot führt.")


def install_pools() -> None:
    """Patch the candidate block and the schema for two pools."""
    original_format = judge.format_candidates
    original_schema = judge.response_schema

    def format_pools(candidates, detailed=0):
        pool1 = [c for c in candidates if c.score >= 0]
        pool2 = [c for c in candidates if c.score < 0]
        text = original_format(pool1, detailed)
        if pool2:
            block = original_format(pool2, 0)
            # Continue the numbering after pool 1.
            for rank in range(len(pool2), 0, -1):
                block = block.replace(f"## {rank}. ", f"## {len(pool1) + rank}. ", 1)
            text += "\n\n---\n\n" + POOL2_HEADER + "\n\n" + block
        return text

    def schema_pools(candidates):
        schema = original_schema(candidates)
        pool1 = [c.code for c in candidates if c.score >= 0]
        schema["properties"]["primary_code"]["enum"] = [*pool1, judge.NO_CODE]
        return schema

    judge.format_candidates = format_pools
    judge._lab_original_schema = schema_pools


def main() -> None:
    """Parse like run.py, patch, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=lab.SPLITS)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-usd", type=float, default=1.5)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    install_pools()   # lab.install_schema wraps the pool schema (areas_first too)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
