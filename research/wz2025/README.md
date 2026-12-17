# WZ 2025 classification research

How well can a language model assign a company its official German industry
code — the **WZ 2025 Unterklasse**, 983 leaf codes of the Statistisches
Bundesamt — from nothing but the company's website? And what does it cost to
do that for about 1.9 million crawled sites?

This folder is the research behind the app's WZ classifier
(`enrichment/wz_classifier/`): the annotation protocol and the reference
labels, the evaluation tools, every measured variant and the reports. It ran
from August to October 2026 in two parts: a research branch of the app
(the labelled pilot and the judge comparison) and a budgeted lab (retrieval
and prompt rounds). Both are merged here.

- [`METHODOLOGY.md`](METHODOLOGY.md) — how it was measured: the golden set,
  the protocol, the scoring.
- [`FINDINGS.md`](FINDINGS.md) — what was learned, including what did not work.
- [`KNOWLEDGE.md`](KNOWLEDGE.md) — the lab's running findings and every
  leaderboard, as the agents read it during the work.

## Method in one paragraph

A crawler turns each site into one compact document (title, meta, headings,
home, services, about and Impressum pages; at most 12,000 characters).
**Retrieval** embeds it with gemini-embedding-001 (1,536 dimensions) and takes
the cosine top 10 of the 983 code vectors. A **judge** model reads the
document and the 10 candidates and, with constrained decoding, picks one
primary code and up to three secondary codes (or none). Everything is scored
against adjudicated reference labels (LLM readers; a person settled 6 sites) at
all five WZ levels (L1 Abschnitt … L5 Unterklasse), with bootstrap intervals and
paired sign tests.

## Data

| set | sites | labels | used for |
|---|---|---|---|
| **golden** (`golden/`) | 400 (397 scored) | primary code: two independent readers on every site, a blind third reader on the 56 disputes, an operator on the 6 the vote could not settle | primary-code accuracy |
| **multi** (`data/multi/`) | 240 (231 with a business) | every activity (main + secondary): two independent annotations per site, an arbiter on the 63 disputes | secondary codes: recall, precision, F1 |

Both are split in half by an md5 of the site URL: agents tuned on **dev**, the
orchestrator measured on **test** only.

**What is not here, and why.** The research read scraped website text,
including Impressum pages with names, e-mail addresses and phone numbers.
None of it is published:

- the site texts (`golden_docs.json`, `multi_docs.json`, the annotators'
  document files, the blind site files, the dispute sheets);
- verbatim quotes and free-text notes in the annotation and label files (the
  codes, confidences and activity names are kept);
- the models' raw answers (`rounds/*/raw/`) and their `evidence` and
  `reasoning` fields in the judge runs;
- everything derived from a production database: the live-pilot tables and
  site lists. Only aggregate numbers are reported below.

Site URLs remain in the label files as the join key of every result, with each
company domain replaced by a pseudonym (`firma-0001.example`), the same one in
every file; the pseudonyms keep each site's md5 split, so the numbers below are
unchanged.

## Headline results

**Judge models on the adjudicated golden** (397 sites; retrieval held fixed,
the pilot prompt `prompts/wz_classify_pilot.txt`; `runs/`, scored by
`tools/compare.py`):

| judge | settings | L1 | L2 | **L5** [95 % CI] | judge $ / 1k sites |
|---|---|---|---|---|---|
| gemini-2.5-flash-lite | temperature 0 | 81.6 % | 79.6 % | **66.0 %** [61.5, 70.5] | 0.56 |
| gemini-2.5-flash-lite (replay) | the same, re-sent | 81.9 % | 79.8 % | 66.2 % [61.7, 70.8] | 0.56 |
| gemini-3.1-flash-lite | thinking minimal, temperature 1 | 87.7 % | 86.1 % | **73.0 %** [68.8, 77.3] | 1.42 |
| gemini-3.5-flash-lite | thinking minimal, temperature 1 | 86.9 % | 85.4 % | 71.8 % [67.0, 76.3] | 1.78 |
| gemini-2.5-flash | thinking budget 0, temperature 0 | 87.4 % | 86.1 % | **75.3 %** [71.0, 79.3] | 1.94 |
| gemini-2.5-flash | default thinking (326 sites; 32 answers cut off) | 79.8 % | 79.1 % | 66.9 % [61.7, 72.1] | 7.60 |

The readers themselves, against the golden they built: Opus 95.7 %, Sonnet
89.4 % (upper bounds, not a ceiling — see `METHODOLOGY.md`). The retriever
offers the reference code in its top 10 on 87.2 % of sites, so no judge in
this setup can pass that.

**The lab, test split** (194 golden sites, 128 multi sites; `results/`,
`harness/board.py`; base = 1.9M sites at batch list prices):

| variant | judge | golden L1 | golden **L5** | multi F1 | $ per base |
|---|---|---|---|---|---|
| `ref31_v4`: prompt V4 | 3.1-flash-lite | 88.1 % | 70.1 % | 52 % | 1,353 |
| **`ret31_snip10`: V4 + snippet index** | 3.1-flash-lite | 88.1 % | **74.2 %** | 50 % | **1,319** |
| `o_final`: snippets + area pool + rules + notes | 3.1-flash-lite | 88.1 % | 74.7 % | 57 % | ~1,870 |
| `lite25_v3`: prompt V3 | 2.5-flash-lite | 78.9 % | 63.4 % | 41 % | 637 |
| **`lr1_Q_k1m`: compact prompt** | 2.5-flash-lite | 82.5 % | **68.0 %** | 39 % | **545** |

**Live pilot** (2026-10, on a copy of a production database; aggregates only):
500 sites, half association members and half map entries with a named contact,
judged by gemini-2.5-flash through the Batch API. 95.8 % crawled; 459 coded,
15 refused, 5 failed (runaway answers, fixed afterwards); 17.6 % got two or
more codes; $0.0014 per verdict. A 100-site interactive re-run gave the same
primary code on 96 of 96. On a second 500-site sample, 3.1-flash-lite and
2.5-flash-lite agreed on the primary code for 67 % of the 458 sites both coded
(associations 55 %, map entries 78 %).

## What shipped into the app

The app classifies with two judge profiles (`enrichment/wz_classifier/`, see
its `README.md`, "Judge profiles"):

- **`standard`**: gemini-3.1-flash-lite with prompt V4
  (`prompts/wz_classify.txt` = `prompts/v4.txt` here) on the snippet index
  (`data/wz2025/wz_index.npz` with `data/wz2025/wz_snippets.jsonl`, generated
  by `retrieval/gen_snippets.py`). This is lab variant `ret31_snip10`: test
  golden L5 74.2 %, about $1,320 per base.
- **`short`**: gemini-2.5-flash-lite with the compact prompt of round lr1/Q
  (`prompts/wz_classify_short.txt` = `rounds/lr1/Q/q_k1.txt`), secondaries
  rated `niedrig` dropped. Lab variant `lr1_Q_k1m`: test golden L5 68.0 %,
  about $545 per base.

The more expensive recipes (`o_final`, `r1_C_notes`: +3 to +8 multi-F1
points over `ret31_snip10` on test, for about 40 % more cost) were measured
and not shipped.

## Reproduce offline

Everything below runs from the repository root with the app's dependencies,
no network, no API key and no database:

```bash
python research/wz2025/tools/golden.py --check                 # the golden is a fresh build
python research/wz2025/tools/compare.py \
    --report research/wz2025/runs/wz_pilot_400_31lite.jsonl     # a judge arm vs the golden
python research/wz2025/harness/board.py --split test --ref ref31_v4
python research/wz2025/harness/board.py --split test --levels --only ref31_v4 ret31_snip10 lr1_Q_k1m
python research/wz2025/harness/errors.py ret31_snip10 multi dev --kind fp
python research/wz2025/harness/agreement.py                    # annotator agreement
python -m pytest research/wz2025/tests -q
```

## Historical only (needs data or keys that are not shipped)

| what | needs | rebuild |
|---|---|---|
| judging again: `harness/run.py`, `run_pools.py`, the round runners `rounds/*/run_*.py` | the site texts and a Gemini key (paid; recorded in `ledger.jsonl`) | site texts: `harness/build_data.py` from a crawl database |
| site texts `data/golden_docs.json`, `data/multi_docs.json` | the crawl database | `harness/build_data.py`, `harness/expand_multi.py` |
| document vectors `data/*_queries_001.npz` | the site texts, a Gemini key (cents) | `retrieval/embed_multi.py`; golden through `retrieval/rlib.py: embed_cached` |
| retrieval caches, snippet matrix, extracted areas | the vectors, a Gemini key | see `retrieval/README.md` |
| local embedding vectors (140 MB) | the site texts, a GPU, torch | see `embeddings/REPORT.md` |
| judge prompts with site text `tokens/prompts_ret31_snip10.jsonl` | the site texts | `tokens/build_prompts.py` |
| raw model answers `rounds/*/raw/` | the site texts, a Gemini key | rerun the round's runner |
| `data/multi/catalog.tsv` (codes with notes, for annotators) | — | derived from `data/wz2025/catalog.json` |

Also not imported: the lab's scratch archive (superseded by the lab, and it
held a third-party paper that is not ours to publish), the engineering logs of
the app feature, the annotators' throwaway helper scripts, the lab's session
diary (its tables are folded into these documents), and the research branch's
pilot pipeline, replay tool and corpus scripts (bound to the old pipeline and
the database; the app's `enrichment/wz_classifier/pipeline.py` replaced them).

## Layout

| path | what |
|---|---|
| `golden/` | the golden set: label pack, `golden.jsonl`, brief, adjudication records |
| `data/` | the lab's frozen inputs: splits, multi sites, candidate lists, the multi annotation |
| `harness/` | the lab: datasets, variants, budgeted runner, metrics, leaderboard |
| `tools/` | `golden.py` (builds the golden), `compare.py` (scores a judge run) |
| `runs/` | the six judge-arm replays on the 400-site pilot |
| `results/` | every lab variant's answers (90 variants; text-free) |
| `prompts/`, `variants/` | judge prompt templates and reference variant specs |
| `retrieval/` | the retrieval agent: brief, log, report, experiments |
| `rounds/` | the prompt rounds: brief, per role report, log, specs, analyses |
| `embeddings/` | local embedding models vs Gemini |
| `tokens/` | token counts and cost per model provider |
| `tests/` | offline tests (run by `mise run test`) |
| `ledger.jsonl`, `budget.json` | every paid lab run and its cost (cap $60, $34.83 spent) |
| `requirements.txt` | extra pins for the token-count scripts |
