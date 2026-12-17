"""Role R's runner (lr2): Q's prompt and schema plus routed hint blocks and
an optional, routed ``abschnitt`` field.

    python research/wz2025/rounds/lr2/R/run_r.py SPEC DATASET dev --agent lr2-R --sec-floor mittel
        [--blocks FILE] [--section [--section-route T]] [--prefill lr1_Q_k1m]
        [--workers 3] [--max-usd 0.5] [--show KEY]

- Schema and floor as ``rounds/lr1/Q/run_q.py`` (``wer`` first, a quote per
  secondary; ``--sec-floor`` drops secondaries below the level).
- ``--blocks FILE``: JSON ``{name: {"route": COND, "text": "..."}}``. A
  document whose candidate list meets COND gets the block's text inserted
  after Q's Merksätze (before the KEINER line). Several blocks may apply.
- ``--section``: P's ``abschnitt`` field (enum of the candidates' sections,
  generated after ``wer`` and before ``primary_code``) and ``[Abschnitt X]``
  tags on the candidate titles; with ``--section-route COND`` only for
  documents meeting COND.
- ``--fields FILE``: JSON ``{name: {"route": COND, "field": NAME, "options":
  [[label, code or null], ...]}}``: a routed enum field generated after
  ``wer`` and before ``primary_code``; options whose code is not among the
  candidates are left out.
- ``--prefill BASE``: a document no route touches gets the identical prompt
  and schema as BASE (the spec's template), so at temperature 0 the same
  answer; its stored BASE row is copied into this variant's results (marked
  ``prefilled_from``) and only routed documents are sent. The determinism
  this relies on is checked in NOTES.md (E0).

Route conditions (on the top-k candidate codes): ``T`` a 94.x or 93.19.0
candidate; ``S94`` a 94.x candidate; ``H`` two or more 55.x candidates;
``F`` a 01.x candidate in the top 3 and a 47.x, 10.x or 11.x candidate;
``all``. One judge call per document; the router only reads the candidate
list: production-viable. Raw answers go to ``raw/<variant>_<dataset>.jsonl``.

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
sys.path.insert(0, str(LAB_DIR / "rounds" / "lr1" / "Q"))
sys.path.insert(0, str(LAB_DIR / "rounds" / "lr1" / "P"))
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import batch, judge  # noqa: E402 - imported after the sys.path setup above
from run_p import SECTION_LABELS, ancestor, tag_block  # noqa: E402 - imported after the sys.path setup above
from run_q import LEVELS, _Reply, q_schema  # noqa: E402 - imported after the sys.path setup above
from shared.wz_taxonomy import get_node  # noqa: E402 - imported after the sys.path setup above

RAW = HERE / "raw"
MARKER = "`KEINER` nur, wenn"


def route(cond: str, codes: list[str]) -> bool:
    """Whether the candidate codes meet a route condition."""
    if cond == "all":
        return True
    if cond == "T":
        return any(c.startswith("94.") or c == "93.19.0" for c in codes)
    if cond == "S94":
        return any(c.startswith("94.") for c in codes)
    if cond == "H":
        return sum(c.startswith("55.") for c in codes) >= 2
    if cond == "F":
        return (any(c.startswith("01.") for c in codes[:3])
                and any(c.startswith(("47.", "10.", "11.")) for c in codes))
    raise ValueError(f"unknown route {cond!r}")


class Router:
    """Which blocks and whether the section field apply to a candidate list."""

    def __init__(self, blocks: dict, section: bool, section_route: str,
                 fields: dict | None = None) -> None:
        self.blocks = blocks
        self.section = section
        self.section_route = section_route
        self.fields = fields or {}

    def field_specs(self, codes: list[str]) -> dict[str, list[str]]:
        """Routed enum fields for these candidates: {field name: option labels}.

        An option is kept when its code is among the candidates or it has no
        code; a field with fewer than two kept options is dropped.
        """
        out = {}
        for spec in self.fields.values():
            if not route(spec["route"], codes):
                continue
            labels = [label for label, code in spec["options"]
                      if code is None or code in codes]
            if len(labels) >= 2:
                out[spec["field"]] = labels
        return out

    def texts(self, codes: list[str]) -> list[str]:
        """The block texts for these candidates, in file order."""
        return [b["text"] for b in self.blocks.values() if route(b["route"], codes)]

    def with_section(self, codes: list[str]) -> bool:
        """Whether these candidates get the abschnitt field and tags."""
        return self.section and route(self.section_route, codes)

    def touched(self, codes: list[str]) -> bool:
        """Whether the prompt or schema differs from the base for these candidates."""
        return (bool(self.texts(codes)) or self.with_section(codes)
                or bool(self.field_specs(codes)))


def install(router: Router) -> None:
    """Patch build_prompt (blocks, tags) and the schema (abschnitt field)."""
    original_build = judge.build_prompt
    original_format = judge.format_candidates

    def build_prompt(document, candidates, language="de", template=None, detailed=0):
        codes = [c.code for c in candidates]
        texts = router.texts(codes)
        if texts:
            assert template.count(MARKER) == 1
            template = template.replace(MARKER, "\n\n".join(texts) + "\n\n" + MARKER)
        prompt = original_build(document, candidates, language, template=template,
                                detailed=detailed)
        if router.with_section(codes):
            block = original_format(candidates, detailed)
            assert prompt.count(block) == 1
            prompt = prompt.replace(block, tag_block(block, candidates))
        return prompt

    judge.build_prompt = build_prompt
    base = getattr(judge, "_lab_original_schema", judge.response_schema)
    q_base = q_schema(base, with_wer=True)

    def schema(candidates):
        out = q_base(candidates)
        codes = [c.code for c in candidates]
        extra = {name: {"type": "STRING", "enum": labels}
                 for name, labels in router.field_specs(codes).items()}
        if router.with_section(codes):
            letters = sorted({ancestor(c, 1) for c in codes} - {""})
            extra["abschnitt"] = {"type": "STRING",
                                  "enum": [SECTION_LABELS.get(x, x) for x in letters]}
        if not extra:
            return out
        props = out["properties"]
        ordered = {"wer": props["wer"], **extra}
        ordered.update({k: v for k, v in props.items() if k != "wer"})
        out["properties"] = ordered
        out["required"] = list(ordered)
        return out

    judge._lab_original_schema = schema


def install_logging(variant: str, dataset: str, floor: str | None) -> None:
    """Log every raw answer; drop secondaries below *floor* (as run_q.py)."""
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


def top_codes(variant: lab.Variant, dataset: str) -> dict[str, list[str]]:
    """The candidate codes each document is shown (as lab.run builds them)."""
    cands = lab.load_candidates(variant.candidates, dataset)
    return {key: [c for c, _ in rows[:variant.top_k] if get_node(c)]
            for key, rows in cands.items()}


def prefill(variant: lab.Variant, dataset: str, split: str, base: str,
            router: Router) -> tuple[int, int]:
    """Copy BASE's rows for documents no route touches; return (copied, routed)."""
    codes = top_codes(variant, dataset)
    rows = lab.load_results(base, dataset, split)
    out = lab.result_path(variant.name, dataset, split)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set(lab.load_results(variant.name, dataset, split))
    copied = routed = 0
    with out.open("a", encoding="utf-8") as handle:
        for item in lab.load_items(dataset, split):
            if router.touched(codes.get(item.key, [])):
                routed += 1
                continue
            if item.key in done or item.key not in rows:
                continue
            handle.write(json.dumps({**rows[item.key], "prefilled_from": base}) + "\n")
            copied += 1
    return copied, routed


def main() -> None:
    """Parse, patch, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=("dev", "test"))  # test: orchestrator only (lab.run)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--sec-floor", choices=LEVELS)
    parser.add_argument("--blocks", type=Path)
    parser.add_argument("--fields", type=Path,
                        help="JSON {name: {route, field, options: [[label, code|null]]}}")
    parser.add_argument("--section", action="store_true")
    parser.add_argument("--section-route", default="all")
    parser.add_argument("--prefill", metavar="BASE")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=0.5)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--show", metavar="KEY", help="print this document's prompt tail")
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    if variant.schema != "default":
        raise SystemExit("run_r.py builds its own schema: set \"schema\": \"default\"")
    blocks = json.loads(args.blocks.read_text("utf-8")) if args.blocks else {}
    fields = json.loads(args.fields.read_text("utf-8")) if args.fields else {}
    router = Router(blocks, args.section, args.section_route, fields)
    install(router)
    if args.show:
        show(variant, args.dataset, args.show)
        return
    if args.prefill:
        copied, routed = prefill(variant, args.dataset, args.split, args.prefill, router)
        print(f"prefill from {args.prefill}: copied {copied}, routed {routed}")
    install_logging(variant.name, args.dataset, args.sec_floor)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


def show(variant: lab.Variant, dataset: str, key: str) -> None:
    """Print the rendered prompt from the decision section on, and the schema keys."""
    from enrichment.wz_classifier.index import Candidate

    lab.install_schema(variant)
    item = next(i for i in lab.load_items(dataset, "dev") if i.key == key)
    cands = [Candidate(c, get_node(c).title, 0.0) for c in top_codes(variant, dataset)[key]]
    template = (LAB_DIR / variant.template).read_text(encoding="utf-8")
    prompt = judge.build_prompt(item.text, cands, item.language, template=template,
                                detailed=variant.detailed)
    head = prompt.find("# KANDIDATEN")
    print(prompt[head:head + 400])
    print("...")
    print(prompt[prompt.find("# SO ENTSCHEIDEST DU"):prompt.find("# BEISPIELE")])
    schema = judge.response_schema(cands)["properties"]
    print({k: v.get("enum", "") for k, v in schema.items() if k != "secondary_codes"})


if __name__ == "__main__":
    main()
