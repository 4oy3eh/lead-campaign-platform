# Retrieval report: better candidate lists for the WZ judge

Agent: retrieval (Opus, effort xhigh), 2026-10-12. Split: **dev only**. The
agent returned this report as text (subagents may not write report files);
the orchestrator saved it unchanged in content. Running log: `NOTES.md`.

Labels: the completed multi consensus. On dev that is 103 labelled sites
with 87 further activities, 63 of them in another division. The board and
`lab.offered` were re-run on these labels at the end.

## Short summary

- **gemini-3.1-flash-lite: `ret31_pool10p3v2`.** Run twice, because 3.1
  samples at temperature 1:

  | | run 1 | run 2 | ref31_v4 |
  |---|---|---|---|
  | golden primary | 82.3 % (paired +15/−8) | 79.8 % (+13/−11) | 78.8 % |
  | multi found | 66 % | 68 % | 56 % |
  | precision | 47 % | 50 % | 45 % |
  | **F1** | **55 %** | **58 %** | 50 % |
  | other division | 59 % | 61 % | 46 % |
  | main | 79 % | 76 % | 76 % |

  Cost: about $1,700 for the base against $1,352 (+26 %): the judge
  $1,475 plus the extraction call and the area embedding $222.
- **gemini-2.5-flash-lite: `ret25_snip8`.** Golden 72.4 % against
  lite25_v3's 70.9 % (+14/−11). Multi equal (F1 39 %), judge 10 % cheaper
  ($575 against $639). No retrieval change raised its F1.
- **One-off:** $1.09 for the code snippets, already paid. Re-embedding the
  base costs about $150 more, but only if the documents were embedded
  before the change.
- **Spent:** $5.98 of the agent's $15. Candidate files and extractions
  exist for every document, test included.
- **Next:**
  1. Run test for both picks. Dev golden differences are not significant
     on their own (p ≈ 0.2); 3.1's golden moves about 2.5 points between
     identical runs.
  2. Combine the two pools with the prompt rounds' rules on what counts
     as a business of its own. The remaining precision loss is the judge
     accepting what the guideline excludes:
     - car financing at a dealer;
     - storage at a steel wholesaler;
     - a hotel's own restaurant.
  3. A cheaper extraction, e.g. only the first ~6,000 characters.

## 0. Summary

Two levers work, on different things.

- **Code side: synthetic website snippets per code.**
  - Each of the 983 codes gets 4 short "typical German company website"
    texts, written by gemini-3.1-flash-lite.
  - A code's score is 0.5 × its official vector + 0.5 × its best
    snippet ("mix").
  - It lifts the **main** code: golden reference in the top 10 88.2 →
    94.6 %, at rank 1 52 → 59 %, mostly in 94.x associations.
  - No per-document cost. On its own it does not help side activities.
- **Query side: one query per business activity.**
  - One cheap gemini-2.5-flash-lite call lists the site's business areas
    in WZ style ("Tätigkeit: Stichwörter").
  - Each area is embedded (RETRIEVAL_QUERY) and retrieves its own codes.
  - It brings the **other activities**: offered in the top 10 69 → 78 %,
    other division 62 → 75 %.
- **The judge must see side codes only in a separate second pool,** which
  the primary code cannot use. With one merged list 3.1 accepts too many of
  them: precision falls and F1 stays flat.

## 1. Free recall (dev, no judge)

g = golden reference offered; mm = multi main; mo = multi further
activities (n 87); mx = further activities in another division (n 63).

| configuration | g@10 | mm@10 | mo@10 | mx@10 | g@15 | mm@15 | mo@15 | mx@15 | g@20 | mm@20 | mo@20 | mx@20 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| cosine (baseline) | 88.2 | 91 | 69.0 | 62 | 93.1 | 95 | 74.7 | 68 | 93.6 | 96 | 79.3 | 75 |
| hybrid BM25 w0.2 | 89.7 | 91 | 65.5 | 57 | 94.1 | 97 | 74.7 | 68 | 97.0 | 98 | 78.2 | 73 |
| cap 4 codes per division | 87.7 | 92 | 65.5 | 65 | 91.1 | 94 | 67.8 | 68 | 91.6 | 95 | 74.7 | 78 |
| snippets (mix) | 94.6 | 92 | 65.5 | 62 | 97.0 | 95 | 74.7 | 70 | 97.0 | 96 | 78.2 | 71 |
| snippets + hybrid w0.2 | 95.6 | 95 | 63.2 | 52 | 96.1 | 97 | 74.7 | 68 | 97.5 | 97 | 80.5 | 76 |
| areas v1 only (HyDE) | 89.2 | 88 | 78.2 | 75 | 92.6 | 93 | 82.8 | 81 | 94.1 | 94 | 83.9 | 83 |
| doc + areas v1, round robin | 95.1 | 92 | 77.0 | 73 | 96.1 | 95 | 82.8 | 81 | 97.0 | 96 | 82.8 | 81 |
| areas v1 ×2, then doc | 93.6 | 92 | 78.2 | 75 | 97.0 | 96 | 85.1 | 83 | 97.5 | 97 | 86.2 | 84 |
| areas v2 only (HyDE) | 91.1 | 87 | 80.5 | 79 | 92.6 | 90 | 83.9 | 83 | 94.1 | 91 | 83.9 | 83 |
| doc + areas v2, round robin | 95.1 | 92 | 78.2 | 75 | 97.0 | 95 | 85.1 | 84 | 97.0 | 97 | 85.1 | 84 |
| areas v2 ×2, then doc | 96.1 | 94 | 77.0 | 73 | 98.5 | 96 | 83.9 | 81 | 98.5 | 98 | 87.4 | 86 |

**How the area rows were built**
- They use the snippet mix on both sides. On the area side it beats the
  official vectors by 3–8 points of mo.
- The "Tätigkeit: Stichwörter" form beats the bare activity title by 4–8
  points.
- v2 is a stricter extraction prompt (section 4).

**Rows on the partial labels only (n 69)**
- Top 7–8 plus the best code of each new division: mo@10 61–68 against 74.
- Snippet subsets (without the side-business snippet, or home + services
  only): within 1–2 points of all four snippets.

Candidate files used end to end (`data/candidates/r_*`, `lab.offered` on the
final labels):

| file | k | golden | multi main | multi others | other division |
|---|---|---|---|---|---|
| baseline | 10 | 88.2 | 91 | 69.0 | 62 |
| r_snip10 | 10 | 94.6 | 92 | 65.5 | 62 |
| r_snip8 | 8 | 91.6 | 90 | 60.9 | 57 |
| r_rr10_docorder (areas v1) | 10 | 95.1 | 92 | 77.0 | 73 |
| r_rr10v2_docorder | 10 | 95.1 | 92 | 78.2 | 75 |
| r_rr8v2_docorder | 8 | 94.6 | 89 | 77.0 | 73 |
| r_a2d15_docorder (areas v1) | 15 | 97.0 | 96 | 85.1 | 83 |
| r_rr15v2_docorder | 15 | 97.0 | 95 | 85.1 | 84 |
| r_pool10p3v2 (pool 1: 10, pool 2: ≤3) | 13 | 97.0 (pool 1: 96.1) | 94 | 81.6 | 79 |
| r_pool8p3v2 (pool 1: 8, pool 2: ≤3) | 11 | 96.1 (pool 1: 94.6) | 93 | 78.2 | 76 |
| r_pool10p5v2 (not judged: same recall as 10p3) | 15 | 97.0 | 95 | 81.6 | 79 |

"docorder" means the chosen set is re-sorted by the document score, so the
main activity's codes come first. Golden reference at rank 1: 52.2 %
(baseline) and 58.6 % (snippet mix); top 3: 71.9 % and 80.3 %.

## 2. End to end (dev)

**Setup**
- Every variant uses the reference's prompt, schema and settings; only the
  candidates and `top_k` change.
- Pool variants run through `run_pools.py`. Pool 2 is shown after pool 1
  under "WEITERE KANDIDATEN — nur für Sekundärcodes", with one line: use one
  only if the site presents that area explicitly as its own business. The
  schema allows pool-2 codes only as secondary codes.

**How cost is shown**
- "judge base $" is the list price at batch rates from the measured tokens,
  for 1.9M documents. The lab's own $/doc is distorted by implicit prompt
  caching.
- "+extr" is the extraction call plus the area embedding: $0.000234 per
  document interactive, about $222 per base in batch.

**gemini-3.1-flash-lite** (paired against ref31_v4)

| variant | candidates | k | golden | paired | found | prec | F1 | xdiv | main | codes/site | judge base $ | +extr | total base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ref31_v4 | baseline | 10 | 78.8 | — | 56 | 45 | 50 | 46 | 76 | 2.04 | 1352 | 0 | 1352 |
| ret31_snip10 | snippets | 10 | 80.8 | +13/−9 | 52 | 44 | 48 | 43 | 76 | 2.11 | 1322 | 0 | 1322 |
| ret31_rr10 | snip + areas v1, merged | 10 | 81.3 | +14/−9 | 63 | 42 | 50 | 57 | 76 | 2.34 | 1331 | 222 | 1553 |
| ret31_rr10v2 | snip + areas v2, merged | 10 | 82.8 | +19/−11 | 66 | 43 | 52 | 57 | 78 | 2.31 | 1324 | 222 | 1546 |
| ret31_a2d15 | areas v1 ×2 + doc | 15 | 82.8 | +16/−8 | 63 | 41 | 50 | 54 | 80 | 2.30 | 1623 | 222 | 1845 |
| ret31_pool8p3v2 | pools 8 + 3 | 11 | 79.8 | +16/−14 | 62 | 44 | 52 | 54 | 77 | 2.19 | 1356 | 222 | 1578 |
| **ret31_pool10p3v2** | pools 10 + 3 | 13 | **82.3** | +15/−8 | **66** | **47** | **55** | 59 | 79 | 2.17 | 1475 | 222 | **1697** |
| ret31_pool10p3v2_rep | the same, run 2 | 13 | 79.8 | +13/−11 | 68 | 50 | 58 | 61 | 76 | 2.19 | 1474 | 222 | 1696 |

**gemini-2.5-flash-lite** (paired against lite25_v3)

| variant | candidates | k | golden | paired | found | prec | F1 | xdiv | main | codes/site | judge base $ | +extr | total base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| lite25_v3 | baseline | 10 | 70.9 | — | 52 | 31 | 39 | 43 | 60 | 2.64 | 639 | 0 | 639 |
| ret25_snip10 | snippets | 10 | 74.4 | +16/−9 | 45 | 29 | 35 | 40 | 64 | 2.67 | 622 | 0 | 622 |
| **ret25_snip8** | snippets | 8 | 72.4 | +14/−11 | 48 | 33 | 39 | 43 | 60 | 2.67 | 575 | 0 | **575** |
| ret25_rr10 | areas v1, merged | 10 | 72.4 | +15/−12 | 49 | 28 | 36 | 47 | 62 | 2.75 | 627 | 222 | 849 |
| ret25_rr10v2 | areas v2, merged | 10 | 72.9 | +20/−16 | 49 | 31 | 38 | 48 | 62 | 2.69 | 623 | 222 | 845 |
| ret25_rr8v2 | areas v2, merged | 8 | 70.9 | +15/−15 | 54 | 31 | 39 | 51 | 61 | 2.71 | 577 | 222 | 799 |
| ret25_pool8p3v2 | pools 8 + 3 | 11 | 72.4 | +16/−13 | 51 | 28 | 36 | 48 | 60 | 2.79 | 636 | 222 | 858 |

Golden by group (dev):

| group | n | offered@10 baseline / snippets | 3.1 right: ref / snip10 / pool run 1 / pool run 2 | 2.5-lite right: lite25_v3 / snip8 |
|---|---|---|---|---|
| 94.x associations | 44 | 36 / 40 | 31 / 32 / 36 / 34 | 24 / 28 |
| 47 retail | 28 | 28 / 28 | 26 / 25 / 26 / 25 | 24 / 23 |
| 46 wholesale | 4 | 4 / 4 | 3 / 3 / 2 / 2 | 4 / 2 |
| 10–32 manufacturing | 10 | 10 / 10 | 8 / 8 / 8 / 8 | 8 / 7 |
| 33/95 repair | 3 | 3 / 3 | 3 / 3 / 3 / 3 | 3 / 3 |

## 3. Recommendation per judge

### gemini-3.1-flash-lite: `ret31_pool10p3v2`

**Configuration**
- Code side: the snippet mix.
- Pool 1: the document vector (unchanged), merged round robin with the
  main area's ranking; 10 codes, sorted by document score.
- Pool 2: the best code of each further extracted area (extraction prompt
  v2) that is not in pool 1; at most 3.
- The prompt shows pool 2 under its own heading; the primary code only
  from pool 1.

**Cost**
- One-off: $1.09 (paid).
- Per document, interactive: judge about $0.00155 plus extraction and
  embedding $0.000234.
- Base, batch: about $1,700 against $1,352, so +$345 (+26 %).

**Cheaper option:** `ret31_rr10v2` (one merged list, k10, no prompt change).
Golden 82.8 %, F1 52 %, main 78 %, about $1,546 per base (+14 %). Its
precision, 43 %, is below the reference.

### gemini-2.5-flash-lite: `ret25_snip8`

- The snippet mix on the code side and the top 8 candidates; no extraction
  call.
- Golden 72.4 % (+14/−11), F1 39 % (equal), precision 33 % (+2), found 48 %
  (−4), main 60 % (equal).
- Judge cost 10 % lower: $575 against $639 per base.
- No retrieval change lifted its multi F1: merged lists, two pools, k8 and
  k10 all land at 36–39 %. It adds about 2.7 codes per site at about 30 %
  precision, whatever it is offered.
- If the primary matters more than multi: `ret25_snip10`, golden 74.4 %
  (+16/−9) but F1 35 %.

### One-off cost (both judges)

- Snippets: 983 codes × 4, generated with gemini-3.1-flash-lite, $1.00;
  their embedding (RETRIEVAL_DOCUMENT, 2.3M characters), $0.09. Paid and
  reusable: `work/snippets_gemini-3.1-flash-lite.jsonl`,
  `work/snip_matrix.npz`.
- **Hidden cost.** Production caches only the top-20 candidates per
  document (the retrieval cache), not the document vectors. A new code
  side means re-embedding every document already processed (about 4,300
  characters each): **~$150 per base** in batch. Nothing if the base is
  embedded after the change.

### Production change (sketch)

1. **`descriptions.py` / `index.py`.**
   - The index gains a snippet matrix [983 × 4 × 1536].
   - The snippets come from a frozen, versioned data file generated once
     with the prompt in `retrieval/gen_snippets.py`, embedded as
     RETRIEVAL_DOCUMENT.
   - Search scores become 0.5 × official + 0.5 × best snippet.
   - The index sha changes, so the retrieval cache invalidates itself.
2. **New `areas.py` (3.1 only).**
   - One gemini-2.5-flash-lite call per document, before retrieval:
     PROMPT_V2 from `retrieval/extract.py`, moved to
     `prompts/wz_areas.txt`; the schema allows up to 5
     {taetigkeit, stichwoerter}.
   - It runs on the same batch-job machinery, so a run becomes
     extract → retrieve → judge, cached per content_hash.
   - Areas are embedded as "taetigkeit: stichwoerter" with
     `embed_queries`, in the same embedding batch as the document.
3. **`retrieval.py`.**
   - `CandidateConfig(mode="pools", pool1=10, pool2=3)`.
   - If the extraction fails or returns one area, pool 2 is empty and the
     run falls back to the snippet variant.
4. **`judge.py`.**
   - `Candidate` gets a `pool` field (the lab marks pool 2 with a negative
     score).
   - `format_candidates` renders pool 2 under its heading; the wording is
     in `retrieval/run_pools.py`.
   - `response_schema` limits `primary_code` to pool 1 plus KEINER.
5. **`batch.py`.** `_rank` takes the area vectors; the retrieval cache
   stores each candidate's pool; the run config key includes the mode, the
   snippet version and the extraction prompt version.

### Risks

- **Dev only.**
  - Golden gains are not significant individually (p ≈ 0.2), though every
    3.1 variant with snippets gains (+13..+19 / −8..−14).
  - Two identical 3.1 runs differ by 2.5 golden points and 3 F1 points.
    With 87 further activities, multi differences of a few points are
    noise.
- **A second LLM call per document:** a new failure point, more latency,
  shared rate limits. The fallback is an empty pool 2.
- **Precision is still limited by the judge.** Area-only codes are right
  about 30 % of the time: car financing at a dealer, storage at a steel
  wholesaler, a hotel's restaurant. The pools curb this; the prompt rules
  must do the rest.
- **Synthetic snippets can pull a wrong code up.** They must be frozen and
  versioned.
- **Some dev overfitting.** The v2 extraction rules were written after
  reading dev errors; its examples were deliberately taken from outside
  dev.
- **Primary restricted to pool 1.** 2 of 203 golden reference codes sit
  only in pool 2.

## 4. What did not work (for KNOWLEDGE.md)

- **Division diversity.**
  - Top N plus the best code of each division not yet in the list: mo@10
    61–68 against 74.
  - At most 3–4 codes per division: costs golden (83–88 @10), gains no
    other activities.
  - The best code of a division the document does not talk about is
    noise.
- **Snippets for side activities.** On their own they lower the other
  activities offered (69.0 → 65.5 @10) and multi F1 (3.1: 50 → 48;
  2.5-lite: 39 → 35).
- **Hybrid BM25 on top of the snippet mix.** At most 1 point on golden,
  lower on other activities.
- **One merged list with side codes for 3.1 (no pools).** Found 56 → 63–66
  but precision 45 → 41–43, so F1 stays at 50–52; at k15 also +20 % cost.
- **A stricter extraction prompt (v2).** Areas per site 3.39 → 2.65 at
  equal recall, but the judge's wrong area-sourced picks stayed.
- **A stronger extractor (3.1-flash-lite, the HyDE upper bound).** Same
  recall as 2.5-flash-lite (others @10 79.3 against 78.2) at 2.6× the
  price.
- **HyDE alone** (areas instead of the document vector). Good on other
  activities (80.5 @10) but below the document ranking on golden (89–91
  against 94.6). It belongs next to the document vector, not in its place.
- **Pool 1 of 8 instead of 10.** Golden 79.8 %, F1 52 %, both worse.
- **Any retrieval change for 2.5-lite's multi F1** (section 3).
- **Dropping secondaries with a poor document rank after judging.** F1 does
  not change: precision rises exactly as much as found falls.

## 5. Spending

The agent spent **$5.98 of its $15**:

| item | cost |
|---|---|
| judge runs (15 variants × golden + multi dev) | $4.37 |
| snippets: generation $1.00 + embedding $0.09 | $1.09 |
| extractions: 2.5-lite v1 $0.14, v2 $0.14; 3.1 upper bound $0.18 | $0.46 |
| multi document vectors $0.04, area embeddings $0.02 | $0.06 |

- Lab total at the end: $7.31 of $60.
- `work/exp_extractor.py` embedded one document at a time: about 310
  ledger lines of about $0.00001 each (under $0.01 together).
- The `r_*` candidate files and the v2 areas cover all documents, dev and
  test, so test needs no new retrieval spending.

## 6. Files (`research/wz2025/retrieval/` unless noted)

- `rlib.py`: shared helpers.
- `embed_multi.py`: writes `research/wz2025/data/multi_queries_001.npz`.
- `gen_snippets.py`: writes `work/snippets_gemini-3.1-flash-lite.jsonl`.
- `extract.py` (prompts v1, v2): writes
  `work/areas_<model>_<dataset>[_v2].jsonl`.
- `cands.py`: builds every `research/wz2025/data/candidates/r_*` file.
- `run_pools.py`: run.py with two pools.
- `run_many.sh`: the judge runs.
- `variants/*.json`: the end-to-end variants.
- `work/exp_*.py`: free-recall experiments.
- `work/final_tables.py`: the section 1 tables.
