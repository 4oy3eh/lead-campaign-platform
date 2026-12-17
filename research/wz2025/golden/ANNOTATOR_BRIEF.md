# Brief: WZ 2025 labelling from website texts

*The brief every reader of the 400-document pack got (Opus, Sonnet and, on the
disputes, Fable). Translated from the Russian original; the template filled in
`{count}` = 400 and the catalog version "WZ 2025, Destatis snapshot
2026-08-07". The `wz2025_codes.txt` it names is the 983 Unterklassen of
`data/wz2025/catalog.json`.*

You label {count} German companies with the official **WZ 2025** classification
(Klassifikation der Wirtschaftszweige, Ausgabe 2025, Statistisches Bundesamt).
This is a reference labelling: an automatic classifier will be measured
against it, so honesty matters more than looking confident.

## CRITICAL: WZ 2025 only, not WZ 2008

WZ 2008 is the previous, **outdated** edition. It is far more common on the
web, and it is easy to produce one of its codes from memory. Both have **the
same code shape** (`70.20.0`) but different meanings, so neither you nor we
can see the mistake.

Where they differ:

- `70.20.0` Unternehmensberatung is Abschnitt **M** in WZ 2008 and **N** in
  WZ 2025
- `66.22.1` Versicherungsmakler is **K** in WZ 2008 and **L** in WZ 2025
- Abschnitt **M** is the liberal professions in WZ 2008 and real estate in
  WZ 2025
- WZ 2008 had 21 sections (A–U) and 839 Unterklassen; WZ 2025 has 22 (A–V)
  and 983

So: **take codes only from the attached file `wz2025_codes.txt`**. It holds all
983 Unterklassen. A code that is not in this file must not be used, however
right it seems.

Catalog version: {wz_version}, Destatis snapshot {snapshot}.

## What to do

For every document decide the **main activity**: what the company mainly earns
its money with, not what is mentioned in passing.

The rules WZ trips over most often:

1. **Brokering is not the business itself.** Whoever brings parties together on
   someone else's account (Makler, Handelsvertreter, Vermittlung) gets the
   brokering code, not the code of the goods brokered.
2. **Manufacturing, trade and repair are different.** For the same goods they
   are always three different codes.
3. **Read the Ausschlüsse** when you check the official description of a code.
   If it says "umfasst nicht: …, siehe XX.XX" and that is exactly what the firm
   does, the code is wrong even if the title fits.

## Lean towards giving a code

WZ 2025 covers practically any organised activity: libraries, allotment
associations, parishes, holiday flats and trade unions all have their codes.

- If at least one code is plausible, give it with `confidence: "niedrig"`.
- `null` only when none of the 983 codes fits in substance.
- An unusual organisation is **not** a reason for `null`.
- A thin text is a reason for low confidence, **not** for `null`.

## Answer format

One JSON line per document, in the same order, without a markdown wrapper and
without line breaks inside a line. Fields:

- `doc` — the document number (`DOC 001` → `1`)
- `id` — the `id:` line of the document
- `primary` — a code from `wz2025_codes.txt`, or `null`
- `confidence` — `"hoch"` / `"mittel"` / `"niedrig"`
- `secondary` — a list of up to 2 codes, only if the text shows a second,
  independent line of business. Listing services within one activity is not a
  second line of business. When in doubt, leave it empty.
- `evidence` — a verbatim quote from the document on which the decision rests
- `note` — free text: what got in the way, if anything

Example (one line in the answer):

    {"doc": 1, "id": "http://example.de/", "primary": "70.20.0",
      "confidence": "hoch", "secondary": [], "evidence": "Wir beraten
      mittelständische Unternehmen", "note": ""}

Consult no one and nothing except the attached code list and the texts
themselves. Disagreement between readers is useful information: it shows how
solvable the task is at all. Do not smooth it over.
