"""Role P's runner: lab.run plus domain-first answer fields and grouped candidates.

    python research/wz2025/rounds/lr1/P/run_p.py SPEC DATASET dev --agent lr1-P
        [--org] [--section] [--division] [--group] [--workers 3] [--max-usd 0.5]

--org       a field ``organisationsart`` (what kind of organisation runs the
            site) generated before the code.
--org-first that field comes first, before V3's ``geschaeftsbereiche``.
--section-first  ``abschnitt`` also comes before ``geschaeftsbereiche``.
--section   a field ``abschnitt`` (WZ Abschnitt, enum = the sections among the
            candidates, with a short label) generated before the code.
--division  a field ``abteilung`` (2-digit WZ Abteilung among the candidates)
            generated after ``abschnitt`` and before the code.
--tag       each candidate's title line ends with "[Abschnitt X]".
--route P  router: only documents with a candidate code starting with P get
            the domain-first prompt (``--route-template``, tagged candidates,
            ``abschnitt`` field); all others get the spec's prompt unchanged.
--group     the candidates are shown grouped under Abschnitt headings (groups
            in order of their best rank; the numbering keeps the rank).

All fields come after V3's ``geschaeftsbereiche`` (areas_first wraps this
schema) and before ``primary_code``. One judge call per document; the extra
fields are only generated, never post-processed: production-viable.
Every raw answer is appended to ``raw/<variant>_<dataset>.jsonl``.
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
import lab  # noqa: E402 - imported after the sys.path setup above
from enrichment.wz_classifier import batch, judge  # noqa: E402 - imported after the sys.path setup above
from shared.wz_taxonomy import get_node, path  # noqa: E402 - imported after the sys.path setup above

RAW = HERE / "raw"

#: Short German labels per Abschnitt (own wording, not the catalog's titles).
SECTION_LABELS = {
    "A": "A Landwirtschaft, Forstwirtschaft, Fischerei",
    "B": "B Bergbau, Gewinnung von Steinen und Erden",
    "C": "C Herstellung von Waren (eigene Produktion)",
    "D": "D Energieversorgung",
    "E": "E Wasser, Abwasser, Abfall, Recycling",
    "F": "F Baugewerbe (Hochbau, Tiefbau, Ausbau, Bauinstallation)",
    "G": "G Handel (Verkauf von Waren, Groß- und Einzelhandel, Kfz-Handel)",
    "H": "H Verkehr, Transport, Lagerei, Post",
    "I": "I Gastgewerbe (Beherbergung, Gastronomie)",
    "J": "J Verlage, Film, Rundfunk, Medieninhalte",
    "K": "K Telekommunikation, IT, Software, Datenverarbeitung",
    "L": "L Finanz- und Versicherungsdienstleistungen",
    "M": "M Grundstücks- und Wohnungswesen",
    "N": "N Freiberufliche, wissenschaftliche und technische Dienstleistungen",
    "O": "O Sonstige wirtschaftliche Dienstleistungen (Vermietung, Personal, "
         "Reisen, Sicherheit, Gebäude, Garten)",
    "P": "P Öffentliche Verwaltung, Sozialversicherung",
    "Q": "Q Erziehung und Unterricht",
    "R": "R Gesundheits- und Sozialwesen",
    "S": "S Kunst, Kultur, Sport, Erholung",
    "T": "T Verbände, Kammern, Vereinigungen, Kirchen; Reparatur; persönliche "
         "Dienstleistungen",
    "U": "U Private Haushalte",
    "V": "V Exterritoriale Organisationen",
}

#: Labels v2 (lr1_P_org on): C and F worded so that a trade fitting on site is F.
LABELS_V2 = {
    **SECTION_LABELS,
    "C": "C Herstellung von Waren in eigener Werkstatt oder Fabrik",
    "F": "F Baugewerbe und Bauhandwerk (Bauen, Ausbau, Einbau und Montage am Bauwerk)",
}

#: Labels v3 (lr1_P_first on): a neutral C label, F as in set 1.
LABELS_V3 = {**SECTION_LABELS,
             "C": "C Verarbeitendes Gewerbe (Herstellung von Waren)"}

ORG_KINDS = [
    "Unternehmen, Betrieb, Praxis oder Selbständige",
    "Verband, Kammer, Innung oder Vereinigung von Betrieben oder Berufsangehörigen",
    "Verein oder Vereinigung von Privatpersonen (Sport, Kultur, Hobby, Förderung, "
    "Politik, Religion)",
    "Öffentliche Einrichtung oder Behörde",
    "Gemeinnütziger Träger von Sozial-, Gesundheits- oder Bildungsangeboten",
]


def ancestor(code: str, level: int) -> str:
    """The ancestor of *code* at *level* (1 Abschnitt, 2 Abteilung), or ''."""
    for node_code in path(code):
        node = get_node(node_code)
        if node is not None and node.level == level:
            return node_code
    return ""


def division_label(code: str) -> str:
    """'NN Titel' for a 2-digit Abteilung."""
    node = get_node(code)
    return f"{code} {node.title}" if node else code


def domain_schema(original, org: bool, section: bool, division: bool):
    """Wrap a schema builder: domain fields before primary_code."""

    def schema(candidates):
        base = original(candidates)
        codes = [c.code for c in candidates]
        extra = {}
        if org:
            extra["organisationsart"] = {"type": "STRING", "enum": list(ORG_KINDS)}
        if section:
            letters = sorted({ancestor(c, 1) for c in codes} - {""})
            extra["abschnitt"] = {"type": "STRING",
                                  "enum": [SECTION_LABELS.get(x, x) for x in letters]}
        if division:
            divs = sorted({ancestor(c, 2) for c in codes} - {""})
            extra["abteilung"] = {"type": "STRING",
                                  "enum": [division_label(d) for d in divs]}
        base["properties"] = {**extra, **base["properties"]}
        base["required"] = [*extra, *base["required"]]
        return base

    return schema


def install_first(fields: list[str]) -> None:
    """Move *fields* before ``geschaeftsbereiche`` (after areas_first ran)."""
    original_install = lab.install_schema

    def install(variant):
        original_install(variant)
        inner = judge.response_schema

        def reordered(candidates):
            schema = inner(candidates)
            props = schema["properties"]
            front = [f for f in fields if f in props]
            schema["properties"] = {**{f: props[f] for f in front},
                                    **{k: v for k, v in props.items() if k not in front}}
            return schema

        judge.response_schema = batch.response_schema = reordered

    lab.install_schema = install


def install_grouping() -> None:
    """Show the candidates grouped under Abschnitt headings."""
    original_format = judge.format_candidates

    def grouped(candidates, detailed=0):
        text = original_format(candidates, detailed)
        blocks = text.split("\n\n## ")
        blocks = [blocks[0]] + ["## " + b for b in blocks[1:]]
        by_section: dict[str, list[str]] = {}
        for candidate, block in zip(candidates, blocks):
            by_section.setdefault(ancestor(candidate.code, 1), []).append(block)
        parts = []
        for letter, members in by_section.items():
            parts.append(f"# ABSCHNITT {SECTION_LABELS.get(letter, letter)}\n\n"
                         + "\n\n".join(members))
        return "\n\n".join(parts)

    judge.format_candidates = grouped


def install_tags() -> None:
    """Append the Abschnitt letter to each candidate's title line."""
    original_format = judge.format_candidates

    def tagged(candidates, detailed=0):
        text = original_format(candidates, detailed)
        for rank, candidate in enumerate(candidates, 1):
            head = f"## {rank}. {candidate.code} — "
            start = text.find(head)
            if start < 0:
                continue
            end = text.find("\n", start)
            end = len(text) if end < 0 else end
            text = (text[:end] + f" [Abschnitt {ancestor(candidate.code, 1)}]"
                    + text[end:])
        return text

    judge.format_candidates = tagged


def tag_block(block: str, candidates) -> str:
    """Append "[Abschnitt X]" to each candidate's title line in *block*."""
    for rank, candidate in enumerate(candidates, 1):
        head = f"## {rank}. {candidate.code} — "
        start = block.find(head)
        if start < 0:
            continue
        end = block.find("\n", start)
        end = len(block) if end < 0 else end
        block = block[:end] + f" [Abschnitt {ancestor(candidate.code, 1)}]" + block[end:]
    return block


def routed(candidates, prefix: str) -> bool:
    """Whether a candidate code starts with *prefix* (the router's condition)."""
    return any(c.code.startswith(prefix) for c in candidates)


def install_router(prefix: str, alt_template: str) -> None:
    """Per document: candidates with a *prefix* code get the domain-first
    prompt (alt template, tagged candidates, ``abschnitt`` field); all
    others get the spec's template and schema unchanged.

    One call per document; the router only looks at the candidate list.
    """
    original_build = judge.build_prompt
    original_format = judge.format_candidates
    alt = (LAB_DIR / alt_template).read_text(encoding="utf-8")

    def build_prompt(document, candidates, language="de", template=None, detailed=0):
        if not routed(candidates, prefix):
            return original_build(document, candidates, language, template=template,
                                  detailed=detailed)
        block = original_format(candidates, detailed)
        prompt = original_build(document, candidates, language, template=alt,
                                detailed=detailed)
        assert prompt.count(block) == 1
        return prompt.replace(block, tag_block(block, candidates))

    judge.build_prompt = build_prompt
    base = getattr(judge, "_lab_original_schema", judge.response_schema)
    with_field = domain_schema(base, org=False, section=True, division=False)
    judge._lab_original_schema = (
        lambda candidates: with_field(candidates) if routed(candidates, prefix)
        else base(candidates))


def install_logging(variant: str, dataset: str) -> None:
    """Append every raw answer to raw/<variant>_<dataset>.jsonl."""
    original_read = batch.read_reply
    RAW.mkdir(exist_ok=True)
    target = RAW / f"{variant}_{dataset}.jsonl"
    lock = threading.Lock()

    def read_reply(doc, response, settings):
        raw = batch.text_of(response)
        with lock, target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": doc.website, "raw": raw},
                                    ensure_ascii=False) + "\n")
        return original_read(doc, response, settings)

    batch.read_reply = read_reply


def main() -> None:
    """Parse, patch, run."""
    parser = argparse.ArgumentParser()
    parser.add_argument("variant", type=Path)
    parser.add_argument("dataset", choices=lab.DATASETS)
    parser.add_argument("split", choices=lab.SPLITS)  # orchestrator copy
    parser.add_argument("--agent", required=True)
    parser.add_argument("--org", action="store_true")
    parser.add_argument("--org-first", action="store_true",
                        help="organisationsart before geschaeftsbereiche")
    parser.add_argument("--section-first", action="store_true",
                        help="abschnitt before geschaeftsbereiche (after organisationsart)")
    parser.add_argument("--section", action="store_true")
    parser.add_argument("--division", action="store_true")
    parser.add_argument("--group", action="store_true")
    parser.add_argument("--labels", type=int, default=1, choices=(1, 2, 3),
                        help="section label set (1: lr1_P_sec, 2: lr1_P_org, 3: neutral C)")
    parser.add_argument("--tag", action="store_true",
                        help="append [Abschnitt X] to each candidate title")
    parser.add_argument("--route", metavar="PREFIX",
                        help="router: documents with a candidate starting with PREFIX get "
                             "--route-template + tags + the abschnitt field")
    parser.add_argument("--route-template", default="rounds/lr1/P/lr1_P_sec.txt")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-usd", type=float, default=0.5)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--show", action="store_true",
                        help="print the first prompt and schema, no call")
    args = parser.parse_args()
    variant = lab.Variant.load(args.variant)
    if args.labels in (2, 3):
        SECTION_LABELS.update(LABELS_V2 if args.labels == 2 else LABELS_V3)
    if args.route:
        install_router(args.route, args.route_template)
    if args.group:
        install_grouping()
    if args.tag:
        install_tags()
    first = (["organisationsart"] if args.org_first else []) + (
        ["abschnitt"] if args.section_first else [])
    if first:
        install_first(first)
    if args.org or args.section or args.division:
        base = getattr(judge, "_lab_original_schema", judge.response_schema)
        judge._lab_original_schema = domain_schema(base, args.org, args.section,
                                                   args.division)
    if args.show:
        show(variant, args.dataset)
        return
    install_logging(variant.name, args.dataset)
    summary = lab.run(variant, args.dataset, args.split, agent=args.agent,
                      workers=args.workers, max_usd=args.max_usd, limit=args.limit)
    print(f"{variant.name} {args.dataset}/{args.split}: answered {summary['answered_now']},"
          f" failed {summary['failed']}, ${summary['usd']:.3f}; lab total "
          f"${lab.spent_usd():.2f} of ${lab.cap_usd():.2f}")
    for line in summary["failures"]:
        print("  failed:", line)


def show(variant: lab.Variant, dataset: str) -> None:
    """Print one rendered prompt's candidate block and the schema (free)."""
    from enrichment.wz_classifier.index import Candidate

    lab.install_schema(variant)
    item = lab.load_items(dataset, "dev")[0]
    cands = [Candidate(c, get_node(c).title, float(s)) for c, s in
             lab.load_candidates(variant.candidates, dataset)[item.key][:variant.top_k]]
    template = (LAB_DIR / variant.template).read_text(encoding="utf-8")
    prompt = judge.build_prompt(item.text, cands, item.language, template=template,
                                detailed=variant.detailed)
    start = prompt.find("# KANDIDATEN")
    print(prompt[start:start + 2500])
    print(json.dumps(judge.response_schema(cands), ensure_ascii=False, indent=1)[:2500])
    print("prompt chars", len(prompt))


if __name__ == "__main__":
    main()
