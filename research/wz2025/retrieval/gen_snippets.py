"""Generate synthetic "typical German company website" snippets per Unterklasse.

    python gen_snippets.py [--model gemini-3.1-flash-lite] [--workers 4] [--limit N]

Appends one line per code to work/snippets_<model>.jsonl ({code, snippets,
usd}); a rerun only does the missing codes. Records the cost in the ledger.

Historical: needs a Gemini API key in the app's `config.json` (paid calls,
recorded in `ledger.jsonl`). Kept as the record of how the published numbers
were produced.
"""
import argparse
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import rlib
from shared.wz_taxonomy import get_node, keywords, leaves

PROMPT = """Du hilfst, eine Suchmaschine für die amtliche Wirtschaftszweig-Klassifikation
WZ 2025 zu verbessern. Die Suche vergleicht Texte von Firmen-Websites mit
Beschreibungen der WZ-Codes. Schreibe für den unten stehenden Code
{n} kurze, realistische Ausschnitte, wie sie auf Websites deutscher Unternehmen
oder Organisationen stehen, die GENAU diese Tätigkeit ausüben.

Regeln:
- Jeder Ausschnitt 40 bis 80 Wörter, auf Deutsch, in der Sprache einer Website
  ("Wir bieten ...", "Unsere Leistungen", "Herzlich willkommen bei ...").
- Ausschnitt 1: Startseite eines typischen kleinen Betriebs oder einer
  typischen Einrichtung mit dieser Tätigkeit als Hauptgeschäft.
- Ausschnitt 2: Seite "Leistungen" / "Angebot" mit den konkreten Produkten
  oder Leistungen, wie Kunden sie nennen (Fachwörter, Produktnamen).
- Ausschnitt 3: Ein Unternehmen aus einer ANDEREN Branche, das diese
  Tätigkeit als zusätzlichen, eigenen Geschäftsbereich anbietet (ein oder zwei
  Sätze zum Hauptgeschäft, der Rest zu diesem Zusatzangebot).
- Ausschnitt 4: "Über uns" mit anderen Worten und anderen Beispielen als 1 und 2.
- Erfundene Firmennamen und Orte sind erlaubt. Keine WZ-Codes, keine
  Wörter wie "Wirtschaftszweig", "Unterklasse", "a. n. g.".
- Bleib innerhalb der Grenzen des Codes: Was unter "Umfasst NICHT" steht,
  gehört zu anderen Codes und darf NICHT als Tätigkeit beschrieben werden
  (z. B. nicht Herstellung statt Handel, nicht Reparatur statt Verkauf).

CODE: {code} — {title}
BEREICH: {context}
UMFASST: {includes}
UMFASST AUCH: {also}
UMFASST NICHT: {excludes}
STICHWÖRTER (Auswahl): {keywords}
"""

SCHEMA = {"type": "OBJECT",
          "properties": {"snippets": {"type": "ARRAY", "items": {"type": "STRING"}}},
          "required": ["snippets"]}


def prompt_for(code: str, n: int = 4) -> str:
    """The generation prompt of one code."""
    from enrichment.wz_classifier.descriptions import _context_line

    node = get_node(code)
    return PROMPT.format(
        n=n, code=code, title=node.title,
        context=_context_line(code).removeprefix("Bereich: "),
        includes=(node.includes or "-")[:1500], also=(node.also_includes or "-")[:600],
        excludes=(node.excludes or "-")[:1200],
        keywords=" | ".join(keywords(code)[:40]) or "-")


def main() -> None:
    """Generate the missing codes' snippets."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="gemini-3.1-flash-lite")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    out = rlib.WORK / f"snippets_{args.model}.jsonl"
    done = set()
    if out.exists():
        done = {json.loads(line)["code"] for line in out.read_text("utf-8").splitlines()
                if line.strip()}
    todo = [c for c in leaves() if c not in done][:args.limit]
    client = rlib.genai_client()
    settings = rlib.settings_for(args.model)
    lock = threading.Lock()
    spent = [0.0]
    failed = []

    def one(code: str) -> None:
        try:
            data, cost = rlib.llm_json(client, settings, prompt_for(code), SCHEMA)
        except Exception as exc:  # noqa: BLE001 - reported, rerun retries
            with lock:
                failed.append(f"{code}: {exc}")
            return
        snippets = [s.strip() for s in data.get("snippets") or [] if s.strip()]
        with lock:
            spent[0] += cost
            with out.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"code": code, "snippets": snippets,
                                         "usd": cost}, ensure_ascii=False) + "\n")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(one, todo))
    rlib.record(f"gen snippets {args.model}", len(todo), spent[0])
    print(f"{len(todo) - len(failed)} codes, ${spent[0]:.4f}, failed {len(failed)}")
    for line in failed[:5]:
        print("  ", line)


if __name__ == "__main__":
    main()
