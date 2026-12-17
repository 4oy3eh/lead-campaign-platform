"""Role Q's runner: lab.run with Q's answer schema, raw logging, optional floor.

    python research/wz2025/rounds/lr1/Q/run_q.py SPEC DATASET dev --agent lr1-Q
        [--no-wer] [--sec-floor mittel|hoch] [--workers 3] [--max-usd 1.0]

Schema, in generation order: ``wer`` (one sentence: who runs the site, what,
for whom) -> primary_code -> primary_evidence -> primary_confidence ->
secondary_codes [{zitat, code, confidence}] -> language_mismatch.
``--no-wer`` drops the ``wer`` field (ablation). ``--sec-floor`` keeps only
secondaries whose own confidence reaches the level (post-processing of the
same answer). One judge call per document: production-viable.

Every raw answer is appended to ``raw/<variant>_<dataset>.jsonl`` here, so
floors can be scored offline (``sim.py``). Copied pattern from
``rounds/r1/B/run_b.py``; nothing outside this folder is edited.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB_DIR = HERE.parents[2]
sys.path.insert(0, str(LAB_DIR / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import batch, judge  # noqa: E402 - imported after the sys.path setup above

RAW = HERE / "raw"
LEVELS = ("niedrig", "mittel", "hoch")


def q_schema(original, with_wer: bool = True):
    """Wrap a schema builder: optional ``wer`` first, a quote per secondary."""

    def schema(candidates):
        base = original(candidates)
        props = base["properties"]
        item = props["secondary_codes"]["items"]
        item["properties"] = {"zitat": {"type": "STRING"}, **item["properties"]}
        item["required"] = ["zitat", *item["required"]]
        order = ["primary_code", "primary_evidence", "primary_confidence",
                 "secondary_codes", "language_mismatch"]
        ordered = {"wer": {"type": "STRING"}} if with_wer else {}
        ordered.update({k: props[k] for k in order})
        base["properties"] = ordered
        base["required"] = list(ordered)
        return base

    return schema


class _Reply:
    """A response proxy whose ``text`` is replaced; everything else delegated."""

    def __init__(self, response, text: str | None) -> None:
        self._response = response
        self.text = text

    def __getattr__(self, name):
        return getattr(self._response, name)


def install_logging(variant: str, dataset: str, floor: str | None) -> None:
    """Log every raw answer; drop secondaries below *floor* if given."""
    original_read = batch.read_reply
    RAW.mkdir(exist_ok=True)
    path = RAW / f"{variant}_{dataset}.jsonl"
    lock = threading.Lock()

    def read_reply(doc, response, settings):
        raw = batch.text_of(response)
        with lock, path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": doc.website, "raw": raw},
                                    ensure_ascii=False) + "\n")
        if floor is None or raw is None:
            return original_read(doc, response, settings)
        data = judge.parse_json_object(raw)
        if data:
            data["secondary_codes"] = [
                entry for entry in data.get("secondary_codes") or []
                if isinstance(entry, dict) and entry.get("confidence") in LEVELS
                and LEVELS.index(entry["confidence"]) >= LEVELS.index(floor)]
            raw = json.dumps(data, ensure_ascii=False)
        return original_read(doc, _Reply(response, raw), settings)

    batch.read_reply = read_reply


def main() -> None:
    """Parse, patch, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=("dev", "test"))  # test: orchestrator only
    parser.add_argument("--agent", required=True)
    parser.add_argument("--no-wer", action="store_true")
    parser.add_argument("--sec-floor", choices=LEVELS)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=1.0)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    if variant.schema != "default":
        raise SystemExit("run_q.py builds its own schema: set \"schema\": \"default\"")
    base = getattr(judge, "_lab_original_schema", judge.response_schema)
    judge._lab_original_schema = q_schema(base, with_wer=not args.no_wer)
    install_logging(variant.name, args.dataset, args.sec_floor)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
