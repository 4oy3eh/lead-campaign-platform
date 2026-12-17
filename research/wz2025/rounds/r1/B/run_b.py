"""Role B's runner: lab.run plus an optional gated answer format and raw logs.

    python research/wz2025/rounds/r1/B/run_b.py SPEC DATASET dev --agent r1-B
        [--pools] [--gate POLICY] [--workers 3] [--max-usd 1.0]

--pools   two candidate pools as in retrieval/run_pools.py (imported, unchanged).
--gate    the gated format: secondaries are answered as ``weitere_bereiche``,
          each with two checks before its code; POLICY decides which codes are
          kept (see ``keep_codes``). One judge call per document, the filter is
          plain post-processing of that answer: production-viable.
--evidence-first  generate primary_evidence before primary_code (with
          areas_first: areas, evidence, code); the schema only, one call.
--sec-quote  each secondary carries a verbatim ``zitat`` generated before its
          code (schema only, after the primary in generation order).
--sec-floor  keep only secondaries whose own confidence is at least this level
          (niedrig / mittel / hoch); post-processing of the stored
          ``self_confidence``, the primary is untouched: production-viable.

Every raw answer is appended to ``raw/<variant>_<dataset>.jsonl`` in this
folder, so other gate policies can be scored offline (``gate_sim.py``).
Everything else is ``lab.run`` unchanged (ledger, budget, results).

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
sys.path.insert(0, str(LAB_DIR / "retrieval"))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import batch, judge  # noqa: E402 - imported after the sys.path setup above

RAW = HERE / "raw"
YES, NO = "ja", "nein"
POLICIES = ("checks", "count", "both", "offer", "none")


def gated_schema(original):
    """Wrap a schema builder: secondaries become checked further areas."""

    def schema(candidates):
        base = original(candidates)
        props = dict(base["properties"])
        codes = list(props["secondary_codes"]["items"]["properties"]["code"]["enum"])
        props.pop("secondary_codes")
        area = {"type": "OBJECT", "properties": {
            "bereich": {"type": "STRING"},
            "zitat": {"type": "STRING"},
            "eigenes_angebot": {"type": "STRING", "enum": [YES, NO]},
            "teil_der_haupttaetigkeit": {"type": "STRING", "enum": [YES, NO]},
            "code": {"type": "STRING", "enum": [*codes, judge.NO_CODE]},
        }, "required": ["bereich", "zitat", "eigenes_angebot",
                        "teil_der_haupttaetigkeit", "code"]}
        ordered = {}
        for name, value in props.items():
            if name == "language_mismatch":
                ordered["anzahl_geschaefte"] = {"type": "STRING",
                                                 "enum": ["eine", "mehrere"]}
                ordered["weitere_bereiche"] = {"type": "ARRAY", "maxItems": 4,
                                               "items": area}
            ordered[name] = value
        required = [r for r in base["required"] if r != "secondary_codes"]
        base["properties"] = ordered
        base["required"] = [*required, "anzahl_geschaefte", "weitere_bereiche"]
        return base

    return schema


def evidence_first(original):
    """Wrap a schema builder: primary_evidence before primary_code."""

    def schema(candidates):
        base = original(candidates)
        props = base["properties"]
        order = ["primary_evidence", "primary_code"]
        base["properties"] = {**{k: props[k] for k in order},
                              **{k: v for k, v in props.items() if k not in order}}
        return base

    return schema


def secondary_quote(original):
    """Wrap a schema builder: each secondary gets a quote before its code."""

    def schema(candidates):
        base = original(candidates)
        item = base["properties"]["secondary_codes"]["items"]
        item["properties"] = {"zitat": {"type": "STRING"}, **item["properties"]}
        item["required"] = ["zitat", *item["required"]]
        return base

    return schema


def keep_codes(data: dict, policy: str) -> list[str]:
    """Secondary codes a gated answer keeps under *policy*.

    checks: both checks pass (eigenes_angebot ja, teil nein);
    count:  every coded area, unless anzahl_geschaefte is "eine";
    both:   checks and count;
    offer:  eigenes_angebot ja only;
    none:   every coded area (no gate).
    """
    if policy in ("count", "both") and data.get("anzahl_geschaefte") == "eine":
        return []
    kept = []
    for area in data.get("weitere_bereiche") or []:
        if not isinstance(area, dict):
            continue
        code = str(area.get("code", ""))
        if not code or code == judge.NO_CODE:
            continue
        offer = area.get("eigenes_angebot") == YES
        part = area.get("teil_der_haupttaetigkeit") == YES
        if policy in ("checks", "both") and not (offer and not part):
            continue
        if policy == "offer" and not offer:
            continue
        kept.append(code)
    return kept


class _Reply:
    """A response proxy whose ``text`` is replaced; everything else delegated."""

    def __init__(self, response, text: str | None) -> None:
        self._response = response
        self.text = text

    def __getattr__(self, name):
        return getattr(self._response, name)


LEVELS = ("niedrig", "mittel", "hoch")


def install_logging(variant: str, dataset: str, gate: str | None,
                    floor: str | None = None) -> None:
    """Log every raw answer; rewrite secondary_codes for a gate or a floor."""
    original_read = batch.read_reply
    RAW.mkdir(exist_ok=True)
    path = RAW / f"{variant}_{dataset}.jsonl"
    lock = threading.Lock()

    def read_reply(doc, response, settings):
        raw = batch.text_of(response)
        with lock, path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": doc.website, "raw": raw},
                                    ensure_ascii=False) + "\n")
        if (gate is None and floor is None) or raw is None:
            return original_read(doc, response, settings)
        data = judge.parse_json_object(raw)
        if data and gate is not None:
            data["secondary_codes"] = [{"code": code, "confidence": "mittel"}
                                       for code in keep_codes(data, gate)]
        if data and floor is not None:
            data["secondary_codes"] = [
                entry for entry in data.get("secondary_codes") or []
                if isinstance(entry, dict) and entry.get("confidence") in LEVELS
                and LEVELS.index(entry["confidence"]) >= LEVELS.index(floor)]
        if data:
            raw = json.dumps(data, ensure_ascii=False)
        return original_read(doc, _Reply(response, raw), settings)

    batch.read_reply = read_reply


def main() -> None:
    """Parse, patch, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=("dev", "test"))  # test: orchestrator only (lab.run checks)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--pools", action="store_true")
    parser.add_argument("--gate", choices=POLICIES)
    parser.add_argument("--evidence-first", action="store_true")
    parser.add_argument("--sec-quote", action="store_true")
    parser.add_argument("--sec-floor", choices=LEVELS)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=1.0)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    if args.pools:
        import run_pools
        run_pools.install_pools()
    if args.gate:
        # lab.install_schema wraps this (areas_first prepends its list).
        base = getattr(judge, "_lab_original_schema", judge.response_schema)
        judge._lab_original_schema = gated_schema(base)
    if args.evidence_first:
        base = getattr(judge, "_lab_original_schema", judge.response_schema)
        judge._lab_original_schema = evidence_first(base)
    if args.sec_quote:
        base = getattr(judge, "_lab_original_schema", judge.response_schema)
        judge._lab_original_schema = secondary_quote(base)
    install_logging(variant.name, args.dataset, args.gate, args.sec_floor)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
