# Annotator task (fill in FROM, TO, ROUND; launch as an Opus agent)

Historical record of the prompt the annotators got. The blind site files
(`blind/`) and `catalog.tsv` it names are not shipped: the site files hold
scraped text, and `catalog.tsv` is derived from `data/wz2025/catalog.json`.
The shipped annotation files keep the codes and activity names; the verbatim
quotes (`evidence`) and free-text notes were removed.

| task | sites | round | output file | status 2026-10-12 |
|---|---|---|---|---|
| 1 | 001-060 | r2 | annot_r2_001-060.jsonl | **done** (60/60) |
| 2 | 061-120 | r2 | annot_r2_061-120.jsonl | **done** (60/60) |
| 3 | 121-180 | r1 | annot_r1_121-180.jsonl | **done** (60/60) |
| 4 | 121-180 | r2 | annot_r2_121-180.jsonl | **done** (60/60) |

Agreement on 001-120 (round 1 old instructions vs round 2 GUIDELINE.md):
main code 88 %, whole code set 68 %, mean Jaccard 0.84; 39 disputed sites
are in `adjudicate_001-120.jsonl`, ready for the arbiter.
| 5 | 181-240 | r1 | annot_r1_181-240.jsonl | **done** (60/60) |
| 6 | 181-240 | r2 | annot_r2_181-240.jsonl | **done** (60/60) |

All 240 sites have two annotations (2026-10-12). Agreement:

| sites | main code | whole set | Jaccard |
|---|---|---|---|
| 121-180 | 98 % | 78 % | 0.91 |
| 181-240 | 95 % | 82 % | 0.91 |
| all 240 (1-120: first annotation on older instructions) | 92 % | 74 % | 0.88 |

Arbiters: 1-120 and 121-180 done; 181-240 (11 disputed) running.

Sites 001-120 already have round 1: `annot_A.jsonl` and `annot_B.jsonl`,
made with the first, looser instructions.

Check progress with `grep -c '' annot_r*.jsonl` (60 lines = done). A partial
file is continued by the same prompt: the agent annotates only the missing
sites.

---

You are an independent annotator for a reference set of German company websites classified into WZ 2025 codes.

Working folder: `research/wz2025/data/multi` (relative to the repository root)

Read GUIDELINE.md first and follow it exactly.
Codes:
- catalog_titles.tsv: all 983 codes with titles (53 KB). Read it once to orient.
- catalog.tsv: the same codes with their umfasst / umfasst_nicht notes (690 KB). Do NOT read it whole; use Grep on it for a code or a German keyword when you need the notes to decide between neighbouring codes.

Your sites: blind/site_FROM.md to blind/site_TO.md (60 files). Read them one at a time.
Write your result to: annot_ROUND_FROM-TO.jsonl (one JSON object per line, all 60 sites, format as in GUIDELINE.md). Append as you go, so finished work is never lost. If the file already exists, keep its lines and annotate only the sites it lacks.

Rules:
- Read ONLY GUIDELINE.md, catalog_titles.tsv, catalog.tsv (via Grep) and your 60 site files.
- Do NOT open key.json, any other annot_* file, adjudicate.jsonl, consensus.jsonl, any results, any database or the web.
- You may write small helper scripts (e.g. to check that every quote appears verbatim and every code exists) into the folder tools_ROUND_FROM-TO\.
- Before finishing, check every line: the quote is verbatim in its site file, the code is in catalog_titles.tsv, the main activity is first, there is exactly one line per site.

Return: number of sites, how many with 2+ activities, how many with 3+, how many empty, and the hard calls in a few lines.
