# WZ 2025 evaluation sets

**The shipped `multi_activity.jsonl` is synthetic:** 26 invented sites on
`.example` domains (51 activities; 24 with a business, 18 of them with two or
more, 2 empty), written by hand in the format below, with real WZ 2025 codes and
invented quotes. The real set (240 sites, verbatim quotes from their pages) is
kept privately and is not in the repository. Everything below describes the
real set: every count and quality figure on this page was measured on it.

## `multi_activity.jsonl` — companies with several distinct activities

**Version 2 (2026-10-12): 240 websites, each coded twice independently, with
an arbiter.** For each site the set lists every activity the company
**explicitly offers as its own line of business** (something a customer can
buy on its own), each coded with a WZ 2025 Unterklasse from the **full**
catalog. The annotators (Claude Opus agents) saw only the site text, never
the classifier's candidates or codes. So the set does not depend on the
retrieval and stays valid when the vectors or the classifier are rebuilt.

- **Sources:**
  - 120 Overture sites from run 10 (the pilot and the live pipeline check):
    60 the classifier gave 2+ codes, 60 one;
  - 60 OSM and 60 Verbände sites from earlier runs, half of each multi-coded.
- **Rules:** `multi_activity_GUIDELINE.md`, built on the WZ / NACE
  principles:
  - main, secondary (for third parties) and ancillary (serving the own
    business) activity;
  - a shop by its main range;
  - one trade = one activity unless offered as a business of its own;
  - plus 14 rules the arbiters settled.
- **Agreement of the two independent annotations,** the ceiling of any
  score on this set:

  | sites | main code | whole code set | Jaccard |
  |---|---|---|---|
  | 1–120 (first annotation on older, looser instructions) | 88 % | 68 % | 0.84 |
  | 121–240 (both on the guideline) | 95–98 % | 78–82 % | 0.91 |

- **Arbiter:** decided the 63 disputed sites; 177 agreed.

One JSON object per line:

```json
{"website": "...", "source": "overture|osm|verbaende", "activities": [
  {"activity": "Gebrauchtwagenhandel", "code": "47.81.1",
   "evidence": "verbatim quote", "main": true}, ...],
 "how": "agreed|adjudicated", "note": "..."}
```

The first activity is the main one. An empty list means a page without a
business (parked domain, error page). 231 sites have activities, 101 of them
two or more.

### What version 1 measured (120 sites, one annotation each, 2026-10-12, gemini-3.1-flash-lite, run 10)

Version 1 had one annotator per site, and it split shops by product group
and trades into their parts. The numbers below are on that version; the lab
(`research/wz2025/`) re-measures everything on version 2.

Activities other than the main one (123):

| | found (exact) | offered in top 10 | top 20 | hybrid top 15 |
|---|---|---|---|---|
| run 10 (prompt of 2026-10-11) | 41 % | 72 % | 81 % | 78 % |

Lost, by cause (73):

| cause | all | in another division than every code given |
|---|---|---|
| not among the 10 candidates (retrieval) | 34 | 22 |
| offered, not chosen (judge) | 27 | 14 |
| the cap of three codes | 12 | 5 |

The main activity was among the candidates 97 % of the time and found 80 %.

**For a rebuild of the vectors.** A third of the lost activities never reach
the judge: one vector over the whole document ranks the main activity's
neighbours first. Examples:

- a Tischlerei that also runs a Bestattungsinstitut;
- a Kfz-Werkstatt with a Pannen- und Abschleppdienst;
- a Gartenbau firm doing Abbrucharbeiten.

Retrieving per section (the services page, the headings) or per activity,
rather than once per document, is the obvious lever. Top 20 alone would
offer 81 % instead of 72 %.

### Prompt variant (2026-10-12)

The shipped rule was: a secondary code "only if the text proves a second
independent business; in doubt, only the primary". The variant (up to three
secondary codes) instead tells the judge that every business area the site
explicitly offers gets its own code, including one in a completely different
branch, with examples (Autohaus: Verkauf + Werkstatt + Waschanlage; a
Tischlerei with Bestattungen). It keeps the rule that a list of services
within one trade is one activity.

Both variants ran on the same candidates, interactive, gemini-3.1-flash-lite:

| | other activities found | of those offered | other division | secondary precision | codes/site | golden primary L5 (397) | $/doc |
|---|---|---|---|---|---|---|---|
| shipped | 41 % (50/123) | 56 % | 32 % (24/76) | 66 % (Klasse 73 %) | 1.63 | 74.1 % | 0.00126 |
| variant | **57 %** (70/123) | **79 %** | **47 %** (36/76) | 60 % (Klasse 67 %) | 2.11 | 74.1 % | 0.00132 |

### Shipped: V4 (2026-10-12), and V3 kept for gemini-2.5-flash-lite

`prompts/wz_classify.txt` is now V4: the variant's rule above plus five
"not a business area of its own" cases taken from its errors:

- a sub-service of the main trade;
- the own delivery of a restaurant;
- what a club or school offers its own members;
- goods sold as part of the own service;
- a remark without an offer.

`judge.MAX_SECONDARY_CODES` is 3 and `CLASSIFIER_VERSION` `wz-batch-3`.

The same 397 golden and 120 multi-activity documents, interactive, same
candidates:

| model / prompt | primary L5 | other activities found | secondary precision | $/doc |
|---|---|---|---|---|
| **3.1-flash-lite / V4 (shipped)** | 73.3 % | 57 % | 62 % | 0.00136 |
| 3.1-flash-lite / shipped before | 74.1 % | 41 % | 66 % | 0.00126 |
| 2.5-flash / new rule | 74.6 % | 56 % | 58 % | 0.00171 |
| 2.5-flash-lite / V3 (backup) | 67.3 % | 52 % | 44 % | 0.00067 |
| 2.5-flash-lite / V4 | 66.0 % | 50 % | 32 % | 0.00057 |
| 2.5-flash-lite / shipped before | 65.5 % | 41 % | 59 % | 0.00051 |

Variants that did not beat V4 on 3.1-flash-lite:

| variant | found | precision |
|---|---|---|
| "areas first" (V2), the business areas listed with a quote before any code | 53 % | 59 % |
| V2 with worked examples (V3) | 52 % | 65 % |

**V3 for gemini-2.5-flash-lite** is kept in `prompts/wz_classify_v3_lite.txt`.
It is not wired into the code: it needs its own response schema, the shipped
one with a first property

```json
"geschaeftsbereiche": {"type": "ARRAY", "maxItems": 4, "items": {"type": "OBJECT",
  "properties": {"bereich": {"type": "STRING"}, "zitat": {"type": "STRING"}},
  "required": ["bereich", "zitat"]}}
```

listed first in `properties` and in `required`. The google-genai SDK keeps the
schema's property order: the raw replies of run 10 come back in it, not
alphabetically. So the model writes the areas before it picks a code.

