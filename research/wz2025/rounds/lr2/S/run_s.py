"""Role S's runner (lr2): Q's schema plus a free-text offers list, raw logging, filters.

    python research/wz2025/rounds/lr2/S/run_s.py SPEC DATASET dev --agent lr2-S
        [--offers] [--sec-floor mittel] [--require-offer] [--pp] [--notes FILE]
        [--workers 3] [--max-usd 1.0]

Schema, in generation order: ``wer`` -> primary_code -> primary_evidence ->
primary_confidence -> [``weitere_angebote``: list of short free-text names,
with ``--offers``] -> secondary_codes [{[angebot], zitat, code, confidence}]
-> language_mismatch. Without ``--offers`` it is exactly Q's schema
(``rounds/lr1/Q/run_q.py``).

Post-processing of the same answer (one judge call per document, so
production-viable):
- ``--sec-floor``: keep secondaries whose own confidence reaches the level;
- ``--require-offer``: keep a secondary only if its ``angebot`` names an
  entry of ``weitere_angebote``, and only the first code per offer;
- ``--pp``: drop secondaries the GUIDELINE calls ancillary, keyed on the
  primary code (``sim_rules.drop(rule="all2")``):
  association 94 -> keep only 85.59 / 85.40 (a public academy, rule 4);
  sports club 93.1 -> no 85.51 / 94 (training, youth of its own members);
  school 85.2 / 85.3 -> no 85.5 / 88.9 / 93 (AGs, Ganztag for its pupils);
  shop 47 -> no second 47 (rule 2); hotel 55 -> no 56 / 93 / 96.2 (one
  house); restaurant 56.1 -> no 56.3 (its own bar).

``--notes FILE`` attaches a note line ("Abgrenzung: ...") to each candidate
whose code starts with a key of the JSON file (longest key wins), as
``rounds/r1/C/run_c.py`` does; a static dict in production.

Every raw answer is appended to ``raw/<variant>_<dataset>.jsonl`` here before
any filter, so filters can be re-scored offline (``sim_s.py``). Copied from
``rounds/lr1/Q/run_q.py``; nothing outside this folder is edited.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAB_DIR = HERE.parents[2]
sys.path.insert(0, str(LAB_DIR / "harness"))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import batch, judge  # noqa: E402 - imported after the sys.path setup above

sys.path.insert(0, str(HERE))
from sim_rules import drop  # noqa: E402 - imported after the sys.path setup above

RAW = HERE / "raw"
HEADER = re.compile(r"^## \d+\. (\d\d\.\d\d\.\d) — ")
LEVELS = ("niedrig", "mittel", "hoch")


def s_schema(original, offers: bool):
    """Wrap a schema builder: ``wer`` first, optional offers list, quote per secondary."""

    def schema(candidates):
        base = original(candidates)
        props = base["properties"]
        item = props["secondary_codes"]["items"]
        head = {"angebot": {"type": "STRING"}} if offers else {}
        item["properties"] = {**head, "zitat": {"type": "STRING"}, **item["properties"]}
        item["required"] = [*head, "zitat", *item["required"]]
        ordered = {"wer": {"type": "STRING"}}
        for key in ("primary_code", "primary_evidence", "primary_confidence"):
            ordered[key] = props[key]
        if offers:
            ordered["weitere_angebote"] = {"type": "ARRAY", "maxItems": 4,
                                           "items": {"type": "STRING"}}
        ordered["secondary_codes"] = props["secondary_codes"]
        ordered["language_mismatch"] = props["language_mismatch"]
        base["properties"] = ordered
        base["required"] = list(ordered)
        return base

    return schema


def norm(text: str) -> str:
    """Lower-case letters and digits, single spaces."""
    return " ".join(re.findall(r"[a-zäöüß0-9]+", str(text or "").lower()))


def filter_secondaries(data: dict, floor: str | None, require_offer: bool,
                       pp: bool) -> list:
    """Apply the post-processing filters to one parsed answer."""
    primary = str(data.get("primary_code", ""))
    offers = {norm(o) for o in data.get("weitere_angebote") or [] if norm(o)}
    kept, used = [], set()
    for entry in data.get("secondary_codes") or []:
        if not isinstance(entry, dict):
            continue
        conf = entry.get("confidence")
        if floor and (conf not in LEVELS or LEVELS.index(conf) < LEVELS.index(floor)):
            continue
        if require_offer:
            offer = norm(entry.get("angebot"))
            if offer not in offers or offer in used:
                continue
            used.add(offer)
        if pp and drop("all2", primary, str(entry.get("code", ""))):
            continue
        kept.append(entry)
    return kept


def install_notes(notes: dict[str, str]) -> None:
    """Wrap judge.format_candidates so each entry carries its note (copied from run_c.py)."""
    original = judge.format_candidates

    def note_for(code: str) -> str | None:
        keys = [k for k in notes if code.startswith(k)]
        return notes[max(keys, key=len)] if keys else None

    def with_notes(candidates, detailed=0):
        out, current = [], None
        for line in original(candidates, detailed).split(chr(10)):
            match = HEADER.match(line)
            if match or line == "":
                if current and (note := note_for(current)):
                    out.append(f"Abgrenzung: {note}")
                current = match.group(1) if match else None
            out.append(line)
        if current and (note := note_for(current)):
            out.append(f"Abgrenzung: {note}")
        return chr(10).join(out)

    judge.format_candidates = with_notes


class _Reply:
    """A response proxy whose ``text`` is replaced; everything else delegated."""

    def __init__(self, response, text: str | None) -> None:
        self._response = response
        self.text = text

    def __getattr__(self, name):
        return getattr(self._response, name)


def install_logging(variant: str, dataset: str, floor: str | None,
                    require_offer: bool, pp: bool) -> None:
    """Log every raw answer, then filter secondaries before parsing."""
    original_read = batch.read_reply
    RAW.mkdir(exist_ok=True)
    path = RAW / f"{variant}_{dataset}.jsonl"
    lock = threading.Lock()
    active = floor is not None or require_offer or pp

    def read_reply(doc, response, settings):
        raw = batch.text_of(response)
        with lock, path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": doc.website, "raw": raw},
                                    ensure_ascii=False) + "\n")
        if not active or raw is None:
            return original_read(doc, response, settings)
        data = judge.parse_json_object(raw)
        if data:
            data["secondary_codes"] = filter_secondaries(data, floor, require_offer, pp)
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
    parser.add_argument("--offers", action="store_true")
    parser.add_argument("--sec-floor", choices=LEVELS)
    parser.add_argument("--require-offer", action="store_true")
    parser.add_argument("--pp", action="store_true")
    parser.add_argument("--notes", type=Path)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=1.0)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.require_offer and not args.offers:
        raise SystemExit("--require-offer needs --offers")
    variant = lab.Variant.load(args.variant)
    if variant.schema != "default":
        raise SystemExit("run_s.py builds its own schema: set \"schema\": \"default\"")
    base = getattr(judge, "_lab_original_schema", judge.response_schema)
    judge._lab_original_schema = s_schema(base, offers=args.offers)
    if args.notes:
        install_notes(json.loads(args.notes.read_text("utf-8")))
    install_logging(variant.name, args.dataset, args.sec_floor, args.require_offer,
                    args.pp)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


if __name__ == "__main__":
    main()
