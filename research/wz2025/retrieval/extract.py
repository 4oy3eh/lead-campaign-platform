"""Cheap LLM pass: the business areas a site offers, as WZ-style statements.

    python extract.py DATASET [--model gemini-2.5-flash-lite] [--workers 4] [--prompt v1|v2]

Writes work/areas_<model>_<dataset>.jsonl ({key, areas: [{taetigkeit,
stichwoerter}], usd}); a rerun does only the missing keys. Label-free, so it
runs on every document of the dataset (the orchestrator can then judge test
without another pass); only dev is evaluated here.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`); the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped. Kept as the record of how the
published numbers were produced.
"""
import argparse
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import rlib
from enrichment.wz_classifier.judge import DOCUMENT_CHAR_LIMIT, _shorten, normalize_document

PROMPT = """Lies den Text einer Firmen-Website. Liste die Geschäftsbereiche, die die
Firma oder Organisation SELBST ausübt oder anbietet: den Hauptbereich zuerst,
dann jeden weiteren Bereich, den die Website als eigenes Angebot führt (etwas,
das ein Kunde für sich allein kaufen oder beauftragen kann), höchstens 5.

Formuliere jeden Bereich als kurze, konkrete Tätigkeitsbeschreibung im Stil
der amtlichen Wirtschaftszweig-Klassifikation, mit den Wörtern des Textes.
Formbeispiele (nicht übernehmen, nur die Form): "Herstellung von Holzfenstern",
"Großhandel mit Getränken", "Einzelhandel mit Fahrrädern", "Reparatur von
Lkw", "Vermietung von Partyzelten", "Betrieb eines Hotels", "Unterricht im
Reiten", "Gebäudereinigung", "Interessenvertretung von Handwerksbetrieben".
Unterscheide Herstellung, Großhandel, Einzelhandel, Reparatur, Vermietung und
Vermittlung. Gib zu jedem Bereich 3 bis 6 Stichwörter aus dem
Text (Produkte, Leistungen).

Nicht aufnehmen: bloße Aufzählungen von Leistungen innerhalb EINES Gewerks
(Heizung, Sanitär und Lüftung sind ein Bereich), Lieferung der eigenen Ware,
Angebote nur für eigene Mitglieder, Hinweise ohne erkennbares Angebot, Firmen
von Partnern oder Kunden.

WEBSITE:
{document}
"""

PROMPT_V2 = """Lies den Text einer Firmen-Website. Liste die Geschäftsbereiche, mit denen
die Firma oder Organisation SELBST Geld verdient: zuerst die Haupttätigkeit
(womit sie laut Text überwiegend ihr Geld verdient), dann höchstens 3 weitere
Bereiche.

Ein weiterer Bereich zählt NUR, wenn die Firma ihn Dritten als eigenes
Geschäft anbietet: etwas, das ein Kunde für sich allein kaufen oder
beauftragen kann, und das die Website als eigenes Angebot präsentiert
(eigene Seite, eigene Kachel, eigener Name, eigene Preise).

KEIN eigener Bereich (nicht aufnehmen):
- Teilleistungen eines Gewerks: Heizung, Sanitär und Lüftung sind EIN
  Bereich; Wartung, Montage, Beratung und Planung der eigenen Produkte oder
  des eigenen Gewerks gehören zum Hauptbereich;
- Produktgruppen eines Ladens: ein Laden ist EIN Einzelhandelsbereich;
- Hilfstätigkeiten für das eigene Geschäft: Lieferung, Lagerung, Transport,
  Verwaltung, Werbung, Verkauf der eigenen Erzeugnisse, eine Vorstufe, deren
  Produkt nicht an Dritte verkauft wird;
- Bestandteile des Hauptangebots, die der Kunde nur zusammen damit bekommt:
  Frühstück in der Pension, Finanzierung beim Möbelkauf, Ersatzteile beim
  Maschinenhersteller, Beratung zum eigenen Sortiment;
- Angebote eines Vereins, Verbands oder einer Schule nur für die eigenen
  Mitglieder oder Schüler;
- Leistungen von Partnern, Hinweise, Nebenbemerkungen ohne erkennbares
  Angebot.

Formuliere jeden Bereich als kurze, konkrete Tätigkeitsbeschreibung im Stil
der amtlichen Wirtschaftszweig-Klassifikation, mit den Wörtern des Textes.
Formbeispiele (nicht übernehmen, nur die Form): "Herstellung von Holzfenstern",
"Großhandel mit Getränken", "Einzelhandel mit Fahrrädern", "Reparatur von
Lkw", "Vermietung von Partyzelten", "Betrieb eines Hotels", "Unterricht im
Reiten", "Gebäudereinigung", "Interessenvertretung von Handwerksbetrieben".
Unterscheide Herstellung, Großhandel, Einzelhandel, Reparatur, Vermietung und
Vermittlung. Gib zu jedem Bereich 3 bis 6 Stichwörter aus dem Text
(Produkte, Leistungen).

WEBSITE:
{document}
"""

PROMPTS = {"v1": PROMPT, "v2": PROMPT_V2}

SCHEMA = {
    "type": "OBJECT",
    "properties": {"bereiche": {"type": "ARRAY", "maxItems": 5, "items": {
        "type": "OBJECT",
        "properties": {"taetigkeit": {"type": "STRING"},
                       "stichwoerter": {"type": "STRING"}},
        "required": ["taetigkeit", "stichwoerter"]}}},
    "required": ["bereiche"],
}


def main() -> None:
    """Extract the missing documents' areas."""
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", choices=("golden", "multi"))
    parser.add_argument("--model", default="gemini-2.5-flash-lite")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--split", default="all")
    parser.add_argument("--prompt", default="v1", choices=tuple(PROMPTS))
    args = parser.parse_args()
    suffix = "" if args.prompt == "v1" else f"_{args.prompt}"
    out = rlib.WORK / f"areas_{args.model}_{args.dataset}{suffix}.jsonl"
    prompt = PROMPTS[args.prompt]
    done = set()
    if out.exists():
        done = {json.loads(line)["key"] for line in out.read_text("utf-8").splitlines()
                if line.strip()}
    texts = rlib.doc_texts(args.dataset)
    keys = [i.key for i in rlib.lab.load_items(args.dataset, args.split)]
    todo = [k for k in keys if k not in done][:args.limit]
    client = rlib.genai_client()
    settings = rlib.settings_for(args.model, max_output_tokens=1024)
    lock = threading.Lock()
    spent = [0.0]
    failed = []

    def one(key: str) -> None:
        document = _shorten(normalize_document(texts[key]), DOCUMENT_CHAR_LIMIT)
        try:
            data, cost = rlib.llm_json(client, settings,
                                       prompt.replace("{document}", document), SCHEMA)
        except Exception as exc:  # noqa: BLE001 - reported, rerun retries
            with lock:
                failed.append(f"{key}: {exc}")
            return
        areas = [a for a in data.get("bereiche") or [] if a.get("taetigkeit")]
        with lock:
            spent[0] += cost
            with out.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"key": key, "areas": areas, "usd": cost},
                                        ensure_ascii=False) + "\n")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(one, todo))
    rlib.record(f"extract areas {args.model} {args.prompt}", len(todo), spent[0],
                args.dataset)
    print(f"{len(todo) - len(failed)} docs, ${spent[0]:.4f} "
          f"(${spent[0] / max(len(todo) - len(failed), 1):.6f}/doc), failed {len(failed)}")
    for line in failed[:5]:
        print("  ", line)


def load(model: str, dataset: str, prompt: str = "v1") -> dict[str, list[dict]]:
    """key -> areas of a finished extraction."""
    suffix = "" if prompt == "v1" else f"_{prompt}"
    path = rlib.WORK / f"areas_{model}_{dataset}{suffix}.jsonl"
    rows = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    return {r["key"]: r["areas"] for r in rows}


if __name__ == "__main__":
    main()
