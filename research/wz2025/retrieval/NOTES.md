# Retrieval agent: running log

Append after every experiment: what, numbers, cost, files.

## 0. Start (2026-10-12)

- Read BRIEF, README, KNOWLEDGE, STATUS, harness (lab.py, run.py, board.py),
  production retrieval / lexical / index / embeddings / descriptions / judge.
- Lab spent at start: $1.33 of $60.
- Baseline board (dev, 72 of 107 multi dev sites labelled at start):
  ref31_v4 golden 78.8 %, multi found 62 / prec 54 / F1 58 / xdiv 53 / main 75;
  lite25_v3 70.9 %, 54 / 35 / 42 / 48 / 60.
- Baseline offered (dev): golden k10 88.2 / k15 93.1 / k20 93.6;
  multi main k10 93.1, others k10 73.9 (n=69), xdiv 68 (n=50).

Plan:
1. embed multi_docs -> data/multi_queries_001.npz (shared).
2. free recall of: hybrid weights, division-diverse lists, per-section /
   per-heading query vectors (no LLM), synthetic code snippets, LLM activity
   extraction (second pass), HyDE.
3. end to end for the 2-3 best, both judges; two-pool prompt if useful.

## 1. Multi vectors (done)

- `embed_multi.py` -> `data/multi_queries_001.npz` (keys, vectors; 240 docs,
  1.0M chars, $0.038, ledger line). Reproduces the cached production
  candidates exactly: top-1 240/240, top-10 sets 240/240.
- Helper module `rlib.py` (recall in memory, candidate writer, LLM call with
  retry + cost, ledger record).

## 2. Free recall: hybrid and division diversity (no cost) — `work/exp_divers.py`

dev; g = golden reference offered, mm = multi main, mo = multi others (n=69),
mx = others in another division (n=50). 72 of 107 multi dev sites labelled.

| config | g@10 | mo@10 | mx@10 | g@15 | mo@15 | g@20 | mo@20 | mx@20 |
|---|---|---|---|---|---|---|---|---|
| cosine (baseline) | 88.2 | 73.9 | 68 | 93.1 | 79.7 | 93.6 | 82.6 | 78 |
| hybrid w0.1 | 90.6 | 71.0 | 66 | 93.1 | 81.2 | 96.1 | 82.6 | 78 |
| hybrid w0.2 | 89.7 | 71.0 | 64 | 94.1 | 81.2 | 97.0 | 82.6 | 78 |
| hybrid w0.3 | 88.2 | 65.2 | 58 | 94.1 | 76.8 | 96.6 | 82.6 | 78 |
| cap 3 per division | 83.3 | 68.1 | 72 | 85.7 | 71.0 | 86.7 | 73.9 | 80 |
| cap 4 per division | 87.7 | 71.0 | 74 | 90.6 | 72.5 | 91.1 | 78.3 | 84 |
| top7 + best of new divisions | 88.2 | 60.9 | 60 | 88.2 | 65.2 | 88.7 | 66.7 | 68 |
| top8 + best of new divisions | 88.7 | 68.1 | 62 | 89.7 | 72.5 | 89.7 | 73.9 | 70 |

Finding: division diversity does NOT bring the other activities; the best code
of an unrepresented division is noise. Hybrid helps golden at k15/20 only.
The 18 missed others at k10 sit at cosine ranks 11-700 (Bestattungen 253,
Hausmeisterdienste 336, Weiterbildung 700, Zeitschrift 119): the whole-doc
vector barely moves for a side business -> needs query-side help (per-activity
queries).

## 3. Synthetic snippets (running)

`gen_snippets.py`, gemini-3.1-flash-lite minimal, 4 snippets/code (home,
services, side business of another firm, about). Test on 3 codes: ~$0.001/code.
Output `work/snippets_gemini-3.1-flash-lite.jsonl`.
- DONE (before the cut-off, logged on resume): all 983 codes in
  `work/snippets_gemini-3.1-flash-lite.jsonl` (4 snippets per code, 980 in
  the full run + 3 in the test), $0.997 + $0.003 = **$1.00** one-off
  (~$0.001 per code). Not embedded yet.

## 4. Business-area extraction (lever 3 input, done before the cut-off)

`extract.py`: gemini-2.5-flash-lite (thinking 0), up to 5 areas per site as
WZ-style statements ("Einzelhandel mit Fahrrädern") + 3-6 keywords each.
Run on ALL documents of both datasets (label-free; only dev is scored).
- `work/areas_gemini-2.5-flash-lite_multi.jsonl` 240 docs, $0.050 (+$0.003 tests)
- `work/areas_gemini-2.5-flash-lite_golden.jsonl` 397 docs, $0.085
- ~$0.000214 per document (interactive price) -> ~$0.000107 batch.
- `work/areas_gemini-3.1-flash-lite_multi.jsonl` 6 docs test only ($0.0035,
  ~3x the price of 2.5-lite) — not pursued.
- Sum lever 3 so far $0.14. Total retrieval spending at resume: $1.18 of $15.

## 5. Resume (2026-10-12, after a usage-limit cut-off)

Next: embed snippets (RETRIEVAL_DOCUMENT) -> free recall; embed areas
(RETRIEVAL_QUERY) -> per-activity retrieval free recall; then end to end.

## 6. Lever 2 free recall: synthetic snippets — `work/exp_snippets.py`

Embedded 983x4 snippets as RETRIEVAL_DOCUMENT (2.33M chars, **$0.087**,
ledger line; cache `work/emb_RETRIEVAL_DOCUMENT.pkl`, matrix
`work/snip_matrix.npz` [983, 4, 1536]). Same dev sets as section 2.

| code score | g@10 | mm@10 | mo@10 | mx@10 | g@15 | mo@15 | g@20 | mm@20 | mo@20 | mx@20 |
|---|---|---|---|---|---|---|---|---|---|---|
| official (baseline) | 88.2 | 93 | 73.9 | 68 | 93.1 | 79.7 | 93.6 | 96 | 82.6 | 78 |
| snippets max | 87.7 | 86 | 53.6 | 50 | 89.7 | 62.3 | 92.6 | 90 | 68.1 | 66 |
| snippets mean-vector | 91.6 | 92 | 60.9 | 60 | 94.1 | 68.1 | 97.5 | 99 | 76.8 | 72 |
| max(official, snip max) | 90.1 | 89 | 53.6 | 50 | 91.6 | 62.3 | 94.1 | 92 | 68.1 | 66 |
| 0.3 off + 0.7 snip max | 91.6 | 92 | 62.3 | 58 | 96.1 | 71.0 | 97.0 | 93 | 78.3 | 74 |
| 0.3 off + 0.7 snip mean | 91.6 | 96 | 71.0 | 68 | 95.6 | 76.8 | 98.5 | 99 | 81.2 | 76 |
| **0.5 off + 0.5 snip max** | **94.6** | 93 | 66.7 | 64 | 97.0 | 75.4 | 97.0 | 96 | 78.3 | 72 |
| 0.5 off + 0.5 snip mean | 91.6 | 96 | 71.0 | 68 | 96.1 | 78.3 | 97.0 | 99 | 81.2 | 76 |
| 0.7 off + 0.3 snip max | 93.1 | 96 | 69.6 | 66 | 96.6 | 76.8 | 97.0 | 96 | 79.7 | 74 |
| 0.7 off + 0.3 snip mean | 91.1 | 96 | 71.0 | 66 | 94.6 | 79.7 | 97.0 | 97 | 82.6 | 78 |

Finding: snippets are a PRIMARY lever (golden @10 +6.4 points with
0.5/0.5 max), not a side-activity lever: the others drop (-7 @10). Snippet
scores pull the main activity's neighbours up and push side businesses down.
=> combine: snippet-mixed list for the main decision + per-activity queries
for the others (two pools or merged).

## 7. Lever 3 free recall: per-area queries — `work/exp_areas.py`

Each extracted area embedded as RETRIEVAL_QUERY, two forms: `title` (the
taetigkeit only) and `title_kw` ("taetigkeit: stichwoerter"). Cost: title
$0.0024, title_kw $0.0089 (both datasets; ~230 chars per doc for title_kw).
Scorers: off = official code vector; mix = 0.5 off + 0.5 max over snippets.
Merges: rr = round robin doc1, area1-1, area2-1, ..., doc2, ...;
docN + areas = doc top N then best 1..3 per area; areasN + doc = best N per
area first, then doc. Rows with g/mm/mo/mx at k10 | k15 | k20.

Best rows (full output reproducible with the script):

| config | g@10 | mm@10 | mo@10 | mx@10 | g@15 | mo@15 | mx@15 | g@20 | mo@20 | mx@20 |
|---|---|---|---|---|---|---|---|---|---|---|
| baseline cosine | 88.2 | 93 | 73.9 | 68 | 93.1 | 79.7 | 74 | 93.6 | 82.6 | 78 |
| title d:off a:off rr | 90.6 | 86 | 73.9 | 68 | 93.6 | 79.7 | 76 | 95.6 | 85.5 | 82 |
| title d:off a:mix doc6+areas | 94.1 | 94 | 78.3 | 74 | 96.6 | 82.6 | 80 | 97.0 | 88.4 | 86 |
| title_kw areas only rr (a:mix) | 89.2 | 90 | 82.6 | 80 | 92.6 | 85.5 | 84 | 94.1 | 85.5 | 84 |
| **title_kw d:off a:mix rr** | **95.1** | 92 | **82.6** | **80** | 96.6 | 85.5 | 84 | 97.5 | 85.5 | 84 |
| **title_kw d:mix a:mix rr** | **95.1** | 94 | **82.6** | **80** | 96.1 | 85.5 | 84 | 97.0 | 85.5 | 84 |
| title_kw d:off a:mix doc6+areas | 96.6 | 93 | 79.7 | 76 | 97.5 | 87.0 | 84 | 98.0 | 89.9 | 88 |
| title_kw d:mix a:mix doc6+areas | 96.1 | 96 | 81.2 | 78 | 97.5 | 85.5 | 84 | 98.0 | 89.9 | 88 |
| title_kw d:off a:mix doc8+areas | 97.0 | 94 | 76.8 | 70 | 98.0 | 87.0 | 84 | 98.0 | 89.9 | 88 |
| title_kw d:off a:mix areas2+doc | 93.6 | 92 | 81.2 | 78 | 97.5 | 88.4 | 86 | 97.5 | 88.4 | 86 |

Findings:
- title_kw (with keywords) > title only, by ~4-8 points on others.
- The snippet-mixed code score helps the AREA queries (a:mix > a:off), i.e.
  snippets do help side activities once the query is per activity.
- Per-area queries also lift the golden primary (the main area is a clean
  query): k10 88.2 -> 95-97.
- n(others) = 69, so +8.7 points = 6 activities; golden n = 203.
Cost per doc: extraction ~$0.000214 interactive + area embedding ~230
chars (~$0.0000086) => ~$0.00011 per doc in batch => ~$210 per base.

## 8. End to end, wave 1 (running) — `cands.py`, `variants/`, `run_many.sh`

`cands.py` builds the files `data/candidates/r_<config>_<dataset>.json`.
Ordering proxy (reference at rank 1 / top 3; the judge tends to pick high
ranks): baseline g@1 52.2 g@3 71.9; snippet-mixed doc ranking g@1 58.6
g@3 80.3 (snippets also sharpen the ORDER). "docorder" = the chosen set
re-sorted by the doc score (main activity's codes first).

Variants (research/wz2025/retrieval/variants/, same prompt/schema as the reference):
- ret31_rr10  = ref31_v4 + r_rr10_docorder (k10)   offered g 95.1 mo 82.6 mx 80
- ret31_snip10 = ref31_v4 + r_snip10 (k10)         offered g 94.6 mo 66.7 mx 64
- ret31_a2d15 = ref31_v4 + r_a2d15_docorder (k15)  offered g 97.0 mo 88.4 mx 86
- ret25_rr10, ret25_snip10 = lite25_v3 + the same k10 files.
Log: work/wave1.log.

### wave 1 result: ret31_rr10 (3.1, r_rr10_docorder, k10) — $0.284 + $0.150
golden 81.3 % (ref 78.8; paired +14/-9, n.s.) | multi found 68 % (62), prec
51 % (54), F1 58 % (58), xdiv 64 % (53), main 76 % (75), codes 2.35 (2.08).
=> recall and primary up, precision down: F1 flat. The judge adds the side
candidates more often, also wrong ones.

Two-pool free recall (cands.build_pools; pool 1 = doc-mix rr with main area,
sorted by doc score; pool 2 = further areas' codes not in pool 1):
| n1 | n2 | main area in pool 1 | pool1 g | pool1 mm | both mo | both mx | size |
|---|---|---|---|---|---|---|---|
| 8 | 3 | yes | 93.1 | 96 | 84.1 | 82 | 10.6 |
| 8 | 3 | no | 91.6 | 93 | 82.6 | 80 | 10.6 |
| 10 | 3 | yes | 95.1 | 96 | 85.5 | 84 | 12.6 |
| 10 | 5 | yes | 95.1 | 96 | 85.5 | 84 | 14.3 |
`run_pools.py` = run.py + pool-2 heading in the prompt + primary enum limited
to pool 1.

### Why precision fell (ret31_rr10 vs ref31_v4, multi dev)
Secondary codes split by source: ref31_v4 43 right / 37 wrong, all from the
baseline top 10. ret31_rr10: 43 right + 7 right NEW (area-sourced) / 26 wrong
old + 22 wrong NEW. The new wrong ones come from areas the extraction listed
but the guideline does not count: financing/insurance at a car dealer,
storage at a steel wholesaler, restaurant + wellness inside a hotel,
grave-stone restoration at a stonemason, CAD/programming at a machining
shop, loan devices at a maker. Once such a code is a candidate, 3.1 adds it.
=> lever: a stricter extraction (guideline definitions: third-party offer,
not ancillary, not a component of the main offer, max 1+3 areas).

## 9. Extraction v2 (strict) — `extract.py --prompt v2`
Prompt follows GUIDELINE.md (secondary vs ancillary activities, one trade =
one area, one shop = one area, components of the main offer, members-only
offers). Its examples are generic, NOT the dev cases above (Pension
breakfast, furniture financing, spare parts), to limit dev overfitting.
Output `work/areas_gemini-2.5-flash-lite_<dataset>_v2.jsonl` (running).

### wave 1 result: ret25_rr10 (2.5-lite, r_rr10_docorder, k10) — $0.134 + $0.071
golden 72.4 % (lite25_v3 70.9) | found 52 % (54), prec 33 % (35), F1 40 %
(42), xdiv 53 % (48), main 65 % (60), codes 2.67 (2.61).
=> the weak judge does not turn the extra offered activities into found
ones; precision drops a bit. Primary up slightly.

## 10. Lever 4 free recall: hybrid BM25 on top of the snippet mix (no cost)
| doc ranking | g@10 | mm@10 | mo@10 | mx@10 | g@15 | mo@15 | g@20 | mo@20 |
|---|---|---|---|---|---|---|---|---|
| official + hybrid w0.1 | 90.6 | 92 | 71.0 | 66 | 93.1 | 81.2 | 96.1 | 82.6 |
| official + hybrid w0.2 | 89.7 | 92 | 71.0 | 64 | 94.1 | 81.2 | 97.0 | 82.6 |
| snip mix (no lexical) | 94.6 | 93 | 66.7 | 64 | 97.0 | 75.4 | 97.0 | 78.3 |
| snip mix + hybrid w0.1 | 94.6 | 94 | 69.6 | 62 | 97.0 | 76.8 | 97.5 | 82.6 |
| snip mix + hybrid w0.2 | 95.6 | 96 | 68.1 | 58 | 96.1 | 76.8 | 97.5 | 82.6 |
| snip mix + hybrid w0.3 | 92.6 | 97 | 66.7 | 58 | 96.1 | 78.3 | 98.0 | 78.3 |
=> once snippets are in, BM25 adds ~1 point at most (noise level): skip it.

Free recall of small k (weak judge): g@k baseline / snip mix:
k3 71.9 / 80.3, k5 80.3 / 86.2, k6 82.8 / 86.7, k8 87.2 / 91.6,
k10 88.2 / 94.6, k12 91.6 / 96.6. Snip mix at k8 > baseline at k10.

### wave 1 result: ret31_snip10 (3.1, r_snip10 = snippet-mixed doc top 10) — $0.281 + $0.149
golden 80.8 % (ref 78.8; paired +13/-9) | found 52 % (62), prec 46 % (54),
F1 49 % (58), xdiv 44 % (53), main 76 %, codes 2.17.
=> snippets alone: primary +2 (n.s.), multi clearly worse (fewer side
activities offered: mo@10 66.7 vs 73.9, and precision down).
vs ret31_rr10 on golden: +7/-8 (same primary).

Secondary codes by distance to the primary (multi dev; right in brackets):
ref31_v4 same group 8 (5), same division 25 (13), other division 47 (25);
ret31_rr10 8 (4) / 25 (13) / 65 (33); ret31_snip10 9 (5) / 23 (11) / 53 (23);
lite25_v3 10 (4) / 28 (11) / 79 (26); ret25_rr10 5 (4) / 24 (5) / 92 (31).
The extra codes are all cross-division; about half are right.

Snippet subsets (free): dropping snippet 3 (side business of another firm)
or keeping home+services only changes free recall by <= 1-2 points: the
side snippet is not what pulls side activities down.

### wave 1 result: ret25_snip10 (2.5-lite, r_snip10) — $0.131 + $0.070
golden 74.4 % (lite25_v3 70.9; paired +16/-9) | found 43 % (54), prec 32 %
(35), F1 37 % (42), xdiv 41 %, main 65 % (60), codes 2.62.
Pattern on both judges: the primary-focused list (snippets) lifts golden,
the diverse list (rr) lifts found; secondary precision caps the F1.

## 11. Extraction v2 result (multi; golden running)
areas per site: v1 3.39 -> v2 2.65. Multi free recall with rr merge (mix/mix):
v1 rr10 mm 94 mo 82.6 mx 80 | rr15 mm 96 mo 85.5 mx 84
v2 rr10 mm 96 mo 82.6 mx 80 | rr15 mm 97 mo 87.0 mx 86
=> fewer, stricter areas, same recall. Cost v2 multi 240 docs (ledger).

Wave 2 prepared (variants/): ret31_rr10v2, ret31_pool10p3v2 (two pools,
run_pools.py, top_k 13), ret25_rr10v2, ret25_rr8v2, ret25_pool8p3v2 (top_k 11).

### wave 1 result: ret31_a2d15 (3.1, r_a2d15_docorder, k15) — $0.347 + $0.182
golden 82.8 % (ref 78.8; paired +16/-8) | found 68 %, prec 48 %, F1 56 %,
xdiv 62 %, main 78 %, codes 2.33; $/doc 0.00171 (+20 %).
=> best golden so far, but k15 costs 20 % more and precision falls further.

## 12. Extraction v2 done; wave 2 launched
v2 cost: multi 236+4 docs $0.053, golden 397 docs $0.088 ($0.000222/doc);
v2 areas embedded (title_kw) $0.0047 + $0.0030.
Files r_rr10v2_docorder, r_rr15v2_docorder, r_rr8v2_docorder (free recall
g 95.1 / 97.0 / 94.6; mo 82.6 / 87.0 / 82.6), r_pool10p3v2 (pool1 g 96.1,
both mo 85.5, mean 12.3 codes), r_pool8p3v2 (pool1 g 94.6, both mo 81.2,
mean 10.3).
Wave 2: ret31_rr10v2, ret31_pool10p3v2, ret25_rr10v2, ret25_pool8p3v2,
ret25_rr8v2. Log work/wave2.log.

## 13. Consolidated free recall (work/final_tables.py; labels as of now, n others 69)
| config | g@10 | mm@10 | mo@10 | mx@10 | g@15 | mo@15 | mx@15 | g@20 | mo@20 | mx@20 |
|---|---|---|---|---|---|---|---|---|---|---|
| cosine (baseline) | 88.2 | 93 | 73.9 | 68 | 93.1 | 79.7 | 74 | 93.6 | 82.6 | 78 |
| hybrid w0.2 | 89.7 | 92 | 71.0 | 64 | 94.1 | 81.2 | 76 | 97.0 | 82.6 | 78 |
| cap 4 per division | 87.7 | 94 | 71.0 | 74 | 91.1 | 72.5 | 76 | 91.6 | 78.3 | 84 |
| snippets 0.5/0.5 max | 94.6 | 93 | 66.7 | 64 | 97.0 | 75.4 | 70 | 97.0 | 78.3 | 72 |
| snippets + hybrid w0.2 | 95.6 | 96 | 68.1 | 58 | 96.1 | 76.8 | 70 | 97.5 | 82.6 | 78 |
| v1 areas only (HyDE) | 89.2 | 90 | 82.6 | 80 | 92.6 | 85.5 | 84 | 94.1 | 85.5 | 84 |
| v1 rr doc/areas | 95.1 | 94 | 82.6 | 80 | 96.1 | 85.5 | 84 | 97.0 | 85.5 | 84 |
| v1 areas x2 then doc | 93.6 | 94 | 82.6 | 80 | 97.0 | 88.4 | 86 | 97.5 | 88.4 | 86 |
| v2 areas only (HyDE) | 91.1 | 90 | 82.6 | 82 | 92.6 | 85.5 | 84 | 94.1 | 85.5 | 84 |
| v2 rr doc/areas | 95.1 | 96 | 82.6 | 80 | 97.0 | 87.0 | 86 | 97.0 | 87.0 | 86 |
| **v2 areas x2 then doc** | **96.1** | 96 | **84.1** | **82** | 98.5 | 89.9 | 88 | 98.5 | 91.3 | 90 |
(snippet-mixed code score on both doc and area side in all area rows)

### wave 2 result: ret31_rr10v2 (3.1, r_rr10v2_docorder, k10) — $0.283 + $0.149
golden 82.8 % (ref 78.8; paired +19/-11) | found 68 %, prec 48 %, F1 57 %,
xdiv 61 %, **main 82 % (75)**, codes 2.36.
Secondaries by source (multi dev): right old 39 / right new 9 / wrong old 27
/ wrong new 24 (ref31_v4: 43 / 0 / 37 / 0). The stricter extraction did NOT
cut the wrong area-sourced picks: v2 still lists car financing, steel
storage, hotel restaurant + wellness, and 3.1 codes them. Area-sourced picks
are right 27 % of the time vs 59 % for codes the baseline also offered.
=> the precision loss is a judge-rule question (what counts as a business);
retrieval can only limit how many side candidates are shown.

## 14. LABELS COMPLETED (consensus.jsonl now 240 sites; multi dev n 103, others n 87)
All multi numbers above (n 72 / others 69) are superseded. Board now:
| variant | golden | vs ref | found | prec | F1 | xdiv | main | codes | $/doc |
|---|---|---|---|---|---|---|---|---|---|
| ref31_v4 | 78.8 | | 56 | 45 | 50 | 46 | 76 | 2.04 | 0.00143 |
| ret31_snip10 | 80.8 | +13/-9 | 52 | 44 | 48 | 43 | 76 | 2.11 | 0.00138 |
| ret31_rr10 | 81.3 | +14/-9 | 63 | 42 | 50 | 57 | 76 | 2.34 | 0.00140 |
| **ret31_rr10v2** | 82.8 | +19/-11 | **66** | 43 | **52** | 57 | 78 | 2.31 | 0.00140 |
| ret31_a2d15 | 82.8 | +16/-8 | 63 | 41 | 50 | 54 | 80 | 2.30 | 0.00171 |
| lite25_v3 | 70.9 | | 52 | 31 | 39 | 43 | 60 | 2.64 | 0.00067 |
| ret25_rr10 | 72.4 | +15/-12 (vs lite) | 49 | 28 | 36 | 47 | 62 | 2.75 | 0.00066 |
| ret25_snip10 | 74.4 | +16/-9 (vs lite) | 45 | 29 | 35 | 40 | 64 | 2.67 | 0.00065 |
Baseline offered multi k10 now: main 91.3, others 69.0 (n 87), xdiv 61.9 (n 63).

Post-hoc filter (free, stored answers): drop a secondary whose doc-level
rank > R. ret31_rr10v2 F1 stays 50-52 for any R (precision up, found down
by the same amount): no gain. Not pursued.

## 15. Wave 2 results (complete labels) — total retrieval spend now $4.87
| variant | golden | paired vs own ref | found | prec | F1 | xdiv | main | codes | $/doc |
|---|---|---|---|---|---|---|---|---|---|
| ref31_v4 | 78.8 | | 56 | 45 | 50 | 46 | 76 | 2.04 | 0.00143 |
| ret31_rr10v2 | 82.8 | +19/-11 | 66 | 43 | 52 | 57 | 78 | 2.31 | 0.00140 |
| **ret31_pool10p3v2** | 82.3 | +15/-8 | **66** | **47** | **55** | 59 | 79 | 2.17 | 0.00147 |
| lite25_v3 | 70.9 | | 52 | 31 | 39 | 43 | 60 | 2.64 | 0.00067 |
| ret25_rr10v2 | 72.9 | +20/-16 | 49 | 31 | 38 | 48 | 62 | 2.69 | 0.00066 |
| ret25_pool8p3v2 | 72.4 | +16/-13 | 51 | 28 | 36 | 48 | 60 | 2.79 | 0.00067 |
| ret25_rr8v2 | 70.9 | +15/-15 | 54 | 31 | 39 | 51 | 61 | 2.71 | 0.00053 |
Costs: ret31_rr10v2 $0.283+$0.149, ret31_pool10p3v2 $0.297+$0.157,
ret25_rr10v2 $0.134+$0.070, ret25_pool8p3v2 $0.136+$0.072, ret25_rr8v2
$0.107+$0.058.
=> 3.1: the two-pool prompt (primary only from pool 1, pool 2 "nur für
Sekundärcodes, nur wenn ausdrücklich eigenes Angebot") is the first config
that lifts precision AND found: F1 +5. 2.5-lite: nothing lifts its F1; its
precision (~30 %) is a judge property.

## 16. Lever 5 (HyDE upper bound): stronger extractor — work/exp_extractor.py
gemini-3.1-flash-lite, prompt v2, dev docs only (107 multi + 203 golden):
$0.063 + $0.113 ($0.00056/doc, 2.6x 2.5-lite). Same dev docs:
| extractor | areas/site | areas only g@10 / mo@10 | rr g@10 / mo@10 | rr g@15 / mo@15 |
|---|---|---|---|---|
| 2.5-flash-lite v2 | 2.76 | 91.1 / 80.5 | 95.1 / 78.2 | 97.0 / 85.1 |
| 3.1-flash-lite v2 | 2.29 | 93.6 / 80.5 | 95.1 / 79.3 | 97.5 / 85.1 |
=> a stronger rewrite does not pay; HyDE alone (areas only) is below the
doc+areas merge on golden. NB: the script embedded per document, which wrote
~310 ledger lines of ~$0.00001 each (total < $0.01); harmless but noisy.

## 17. Wave 3 (running): ret31_pool8p3v2, ret31_pool10p3v2_rep, ret25_snip8
- pool10p5v2 dropped before running: its free recall equals pool10p3v2
  (v2 yields <= 3 further areas, extra slots only add 2nd-best codes).
- ret31_pool8p3v2 (3.1, pool 1 = 8, pool 2 <= 3, top_k 11) — $0.289 + $0.153:
  golden 79.8 % (+16/-14) | found 62, prec 44, F1 52, xdiv 54, main 77,
  codes 2.19, $/doc 0.00143. Worse than pool 1 = 10 on everything.
- NOTE: the Write tool refuses REPORT.md for a sub-agent ("return findings
  as text"); the report goes into the hand-back message instead.

## 18. Wave 3 results + final board (labels complete, 240 sites)
- ret31_pool10p3v2_rep (same config, second run) — $0.315 + $0.166:
  golden 79.8 % (+13/-11 vs ref) | found 68, prec 50, F1 58, xdiv 61, main 76.
  vs first run: identical prompts and token counts; 6 primaries differ, 5:1
  for run 1 => 3.1 (temperature 1) golden run-to-run spread ~2.5 points.
  Two runs: golden 82.3 / 79.8 (mean 81.0, +2.2), F1 55 / 58 (mean 56.5, +6.5).
  ($/doc 0.00147 vs 0.00155 at equal tokens: implicit prompt caching.)
- ret25_snip8 (2.5-lite, snippet doc top 8) — $0.123 + $0.065:
  golden 72.4 % (+14/-11 vs lite25_v3) | found 48, prec 33, F1 39, xdiv 43,
  main 60; prompt 4718 tokens => -10 % judge cost.
- List-price judge cost from tokens (batch, per base): ref31_v4 $1352,
  ret31_pool10p3v2 $1475 (+490 prompt tokens for pool 2), ret31_rr10v2 $1324,
  ret31_snip10 $1322, ret31_a2d15 $1623, ret31_pool8p3v2 $1356; lite25_v3
  $639, ret25_snip10 $622, ret25_snip8 $575, ret25_rr8v2 $577, ret25_rr10v2
  $623, ret25_pool8p3v2 $636. Extraction + area embedding: +$222 per base.

## 19. 94.x and neighbours (golden dev, snippet lever)
| group | n | offered@10 base / snip | rank 1 base / snip | 3.1 right ref / snip10 / pool / pool rep | 2.5 right lite25_v3 / snip8 |
|---|---|---|---|---|---|
| 94.x associations | 44 | 36 / 40 | 16 / 18 | 31 / 32 / 36 / 34 | 24 / 28 |
| 47 retail | 28 | 28 / 28 | 19 / 21 | 26 / 25 / 26 / 25 | 24 / 23 |
| 46 wholesale | 4 | 4 / 4 | 0 / 1 | 3 / 3 / 2 / 2 | 4 / 2 |
| 33/95 repair | 3 | 3 / 3 | 3 / 3 | 3 / 3 / 3 / 3 | 3 / 3 |
| 10-32 manufacturing | 10 | 10 / 10 | 6 / 6 | 8 / 8 / 8 / 8 | 8 / 7 |
=> the golden gain sits mostly in 94.x (the known weak spot); retail /
repair / manufacturing were already offered and do not move.

## 20. Conclusion (final; report content delivered in the hand-back message)
- 3.1: recommend ret31_pool10p3v2 (snippet code side + per-area queries, two
  pools, primary only from pool 1). Two runs: golden 82.3 / 79.8 (ref 78.8),
  found 66 / 68 (56), prec 47 / 50 (45), F1 55 / 58 (50). Base cost at list
  price, batch: judge $1475 + extraction/embedding $222 = ~$1700 (ref $1352).
- 2.5-lite: recommend ret25_snip8 (snippet code side, top 8, no extraction):
  golden 72.4 (+14/-11), F1 39 (=), prec 33 (+2), judge -10 % ($575 vs $639).
  No retrieval change raised its F1.
- One-off: snippets $1.00 + embedding $0.09 (paid). Re-embedding of the base
  (~$150) only if the documents were embedded before the change.
- Candidate files and v2 areas exist for ALL documents (dev and test), so the
  orchestrator can judge test without new retrieval spending.
- Spent by retrieval: $5.98 of $15 (judge $4.37; snippets $1.09; extraction
  $0.46; embeddings $0.06).
- Final board and lab.offered re-run on the completed labels (240 sites).
