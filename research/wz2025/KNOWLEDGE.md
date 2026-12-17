# Shared knowledge (read before proposing anything)

Maintained throughout the research. Facts are measured unless marked
*(guess)*.

## The system

- **Crawl.** One compact document per site: TITLE, META, H1-H3, HOME,
  LEISTUNGEN (services page), UEBER (about page) and IMPRESSUM. The judge
  sees at most 12,000 characters, with whitespace collapsed.
- **Retrieval** (`enrichment/wz_classifier/index.py`, `retrieval.py`,
  `descriptions.py`):
  - gemini-embedding-001 (1536 dims) embeds the whole document once;
  - the index holds 983 Unterklassen, one vector each, embedded from
    title, ancestor breadcrumb, official Erläuterung and Stichwörter;
  - the judge gets the cosine top 10.
  - Hybrid (BM25 over character 5-grams + RRF, `lexical.py`) exists and is
    off.
- **Judge** (`judge.py`, prompt `prompts/wz_classify.txt` = `research/wz2025/prompts/v4.txt`):
  - constrained decoding: codes come only from the candidates;
  - one primary code, up to 3 secondary codes, `KEINER` allowed.
  - The SDK keeps the schema's property order: today `primary_code` is
    generated before `primary_evidence`.
- **Models:**

  | model | settings | $/doc interactive | whole base, batch |
  |---|---|---|---|
  | gemini-3.1-flash-lite | thinking_level minimal, temperature 1, stochastic | ~0.00136 | ~$1,300 |
  | gemini-2.5-flash-lite | thinking_budget 0, temperature 0 | ~0.0006 | ~$550 |

## Measured so far (before the lab's dev/test split; full sets)

| configuration | golden primary (397) | multi found | multi prec |
|---|---|---|---|
| 3.1 / old prompt | 74.1 % | 41 % | 66 % |
| **3.1 / V4 (shipped)** | 73.3 % | 57 % | 62 % |
| 2.5-flash / new rule | 74.6 % | 56 % | 58 % |
| 2.5-lite / old prompt | 65.5 % | 41 % | 59 % |
| 2.5-lite / V3 (backup) | 67.3 % | 52 % | 44 % |
| 2.5-lite / V4 | 66.0 % | 50 % | 32 % |

A repeat of the same variant on 3.1 gave the same counts (50 / 70 found):
run-to-run noise is small.

**Did not help on 3.1:**
- "areas first": the schema lists the business areas with quotes before
  any code (V2): 53 % found;
- V2 plus worked examples (V3): 52 % found, precision 65 %.

On 2.5-lite V3 was the best, but its secondary precision is low: it adds
too many codes.

**Retrieval facts** (golden; share of documents whose reference code is
among the candidates):

| retrieval | top 5 | top 10 | top 15 | top 20 |
|---|---|---|---|---|
| vector | 79.1 % | 87.2 % | 92.2 % | 93.5 % |
| hybrid w = 0.2 | 77.3 % | 89.4 % | 94.2 % | 96.2 % |

- gemini-embedding-2 is worse (top 10: 85.4 %).
- With 2.5-lite, more candidates hurt:

  | candidates | primary | reference offered | judge right when offered |
  |---|---|---|---|
  | vector top 10 | 66.2 % | 87.2 % | 76 % |
  | vector top 20 | 64.2 % | 93.5 % | 68.7 % |

- 3.1 is right ~85 % of the time when the reference is offered.
- Multi set, activities besides the main one:
  - offered: top 10 72 %, top 20 81 %, hybrid 15 78 %;
  - main activity offered 97 %.
  - Of the 73 lost under the old prompt: 34 never offered, 27 offered but
    not chosen, 12 hit the code cap.
- Associations (94.x) are a weak spot of retrieval.
- A local cross-encoder reranker was tried earlier: bad and slow.
- The judge's self-reported confidence barely separates right from wrong
  (0.92 vs 0.84), so cascades keyed on it do not pay.

**Annotation quirks** (being fixed by a second annotation and an arbiter,
see `data/multi/GUIDELINE.md`): the first annotators split shops by product
group and trades into their parts. WZ codes a shop by its main range and a
trade as one activity.

## Lab leaderboard

**Multi labels are the consensus** (`data/multi/consensus.jsonl`): two
independent annotations per site plus an arbiter, all 240 sites.

Annotator agreement, the ceiling of the metrics:

| sites | main code | whole code set | Jaccard |
|---|---|---|---|
| 1–120 (first annotation on older, looser instructions) | 88 % | 68 % | 0.84 |
| 121–180 (both on GUIDELINE.md) | 98 % | 78 % | 0.91 |

Against the consensus, the shipped V4 adds more secondary codes than the
annotators accept. Precision is the weak side; recall is fine.

**All 240 sites labelled (2026-10-12, midday).** On the final consensus the
labelled sites are:

| split | sites | with 2+ activities | further activities |
|---|---|---|---|
| dev | 103 | 45 | 87 |
| test | 128 | 56 | 98 |

| variant | split | golden primary | multi found | prec | F1 | main |
|---|---|---|---|---|---|---|
| ref31_v4 | dev | 78.8 % | 56 % | 45 % | 50 % | 76 % |
| lite25_v3 | dev | 70.9 % | 52 % | 31 % | 39 % | 60 % |
| ref31_v4 | test | 70.1 % | 57 % | 48 % | 52 % | 73 % |
| lite25_v3 | test | 63.4 % | 50 % | 35 % | 41 % | 62 % |

The precision of the secondary codes is the weak side on the strict
consensus: V4 gives about 2 codes per site, the annotators about 1.8.

The arbiters' rules, applied to the consensus (worth turning into prompt
rules):
- A trade's sub-services are one code unless the site presents them as a
  business of its own (own page, tile, brand or crew).
- One shop gets one retail code for its main range. The firm's own
  manufacturing (a sewing atelier) or repair is a separate code.
- An integrated upstream stage whose product is not sold to third parties
  is not a secondary activity: own vineyard for own wine, own slaughtering.
- A named, fee-charging academy of an association is coded separately:
  85.59.2 for qualifications for a role, 85.59.9 otherwise.
- Neighbouring codes are decided by the catalog's umfasst / umfasst nicht
  notes, not the titles.
- The main activity is what the text says the firm mainly does and invests
  in, not what the name or META claims.
- What is not the firm's own business, and notices to customers, are not
  coded.

## Retrieval (step 2, `retrieval/REPORT.md`; dev)

**Two levers work, on different things.**
- **Code side, synthetic website snippets.**
  - 4 per code, generated once for $1.09; score = 0.5 × official vector +
    0.5 × best snippet.
  - Lifts the **main** code: golden offered@10 88 → 95 %, rank 1 52 → 59 %,
    mostly 94.x associations.
  - No per-document cost.
- **Query side, one query per business activity.**
  - A cheap 2.5-flash-lite extraction lists the site's areas as
    "Tätigkeit: Stichwörter"; each area retrieves its own codes.
  - Lifts the **further activities**: offered@10 69 → 78 %, other division
    62 → 75 %.
  - ~$222 per base.
- **3.1 must get the side codes in a separate second pool,** which the
  primary cannot use. Merged into one list, precision falls and F1 stays
  flat.

**Dev picks:**

| judge | pick | golden | F1 | cost per base |
|---|---|---|---|---|
| 3.1 | `ret31_pool10p3v2` | 82.3 / 79.8 % (two runs) vs 78.8 | 55 / 58 % vs 50 | $1,700 vs $1,352 |
| 3.1, cheaper | `ret31_rr10v2` (merged list) | 82.8 % | 52 % | $1,546 |
| 2.5-lite | `ret25_snip8` | 72.4 % vs 70.9 | 39 % (equal) | $575 vs $639 |

**No retrieval change raised 2.5-lite's multi F1.** It adds about 2.7 codes
per site at about 30 % precision, whatever it is offered. Its limit is the
judge, not the candidates.

**Did not work:**
- division diversity (top N + best of other divisions; caps per division);
- snippets for side activities;
- hybrid BM25 on top of snippets;
- one merged list with side codes for 3.1;
- a stronger extractor (3.1 = 2.5-lite recall at 2.6× the price);
- HyDE instead of the document vector (it belongs next to it);
- pool 1 of 8;
- dropping low-ranked secondaries after judging.

**Remaining precision loss is the judge accepting what the guideline
excludes:** car financing at a dealer, storage at a steel wholesaler, a
hotel's own restaurant. This is prompt work.

### Retrieval on test (orchestrator, 2026-10-12)

Test split, list prices (`base $` without the extraction; pools and merged
areas add $222):

| variant | golden | paired | found | prec | F1 | xdiv | main | base $ |
|---|---|---|---|---|---|---|---|---|
| ref31_v4 | 70.1 % | — | 57 % | 48 % | 52 % | 45 % | 73 % | 1,353 |
| ret31_snip10 | 74.2 % | +18/−10 | 55 % | 46 % | 50 % | 42 % | 78 % | 1,319 |
| ret31_rr10v2 | 73.2 % | +16/−10 | 60 % | 42 % | 49 % | 52 % | 73 % | 1,318 + 222 |
| ret31_pool10p3v2 | 70.1 % | +12/−12 | 60 % | 44 % | 51 % | 55 % | 75 % | 1,466 + 222 |
| the same, run 2 | 70.6 % | +13/−12 | 59 % | 43 % | 50 % | 52 % | 76 % | 1,469 + 222 |
| lite25_v3 | 63.4 % | — | 50 % | 35 % | 41 % | 42 % | 62 % | 637 |
| ret25_snip10 | 64.9 % | +17/−14 | 47 % | 33 % | 39 % | 37 % | 61 % | 631 |
| ret25_snip8 | 64.9 % | +14/−11 | 46 % | 29 % | 35 % | 35 % | 66 % | 577 |

Dev and test together (397 golden, 231 multi sites; paired against the
same judge's reference):

| variant | golden | paired, p | found | prec | F1 | xdiv | main |
|---|---|---|---|---|---|---|---|
| ref31_v4 | 74.6 % | — | 57 % | 46 % | 51.0 % | 45 % | 74 % |
| ret31_snip10 | 77.6 % | +31/−19, 0.12 | 54 % | 45 % | 49.1 % | 43 % | 77 % |
| ret31_rr10v2 | 78.1 % | +35/−21, 0.08 | 63 % | 43 % | 50.7 % | 54 % | 75 % |
| ret31_pool10p3v2 | 76.3 % | +27/−20, 0.38 | 63 % | 45 % | 52.5 % | 57 % | 77 % |
| the same, run 2 | 75.3 % | +26/−23, 0.78 | 63 % | 46 % | 53.5 % | 56 % | 76 % |
| lite25_v3 | 67.3 % | — | 51 % | 33 % | 40.0 % | 42 % | 61 % |
| ret25_snip10 | 69.8 % | +33/−23, 0.23 | 46 % | 31 % | 37.1 % | 39 % | 62 % |
| ret25_snip8 | 68.8 % | +28/−22, 0.48 | 47 % | 31 % | 37.0 % | 39 % | 63 % |

**What held on test:**
- **Snippets lift 3.1's main code** by about 3 points on both halves, at no
  cost per document. Not significant on its own; every snippet variant
  points the same way.
- **Areas (merged or pools) find more activities in another division,**
  45 → 54–57 % on both halves. Precision does not rise with it, so F1 gains
  only 0–2.5 points pooled and none on test alone. The pool variant's dev
  F1 of 55/58 did not hold (51/50 on test): dev was tuned on.
- **2.5-lite gains nothing from retrieval.** Its main code moves by noise
  and F1 falls.

**So the next lever is the judge's precision.** The pool base offers the
most correct further activities (63 % found, 57 % in another division) and
wastes them on false secondaries: on dev, 65 false secondary codes against
30 missed activities (`harness/errors.py ret31_pool10p3v2 multi dev`).
Rounds start there.

## Round log

*(one paragraph per round: proposals, dev result, test result, decision)*

**r1 / A, rules from errors** (`rounds/r1/A/REPORT.md`).
- **Proposal `r1_A_pool2`:** V4 unchanged, plus typed "not a business area of its own" bullets: associations' member services, add-ons to selling, one house in hospitality, the same activity for another object, umbrella operators. Plus a three-question test applied only to pool-2 codes.
- **Dev, two runs:** precision 48.5 → 56.5 %, found 67 → 59 %, F1 +1 point, golden +2.7 points.
- **Test, two runs** (orchestrator; reference `ret31_pool10p3v2`):

  | variant | golden | vs pool base | found | prec | F1 | xdiv | codes |
  |---|---|---|---|---|---|---|---|
  | r1_A_pool2 | 72.2 / 73.7 % | +5/−1, +8/−1* | 58 % | 50 % | **54 %** | 50 % | 1.86–1.90 |
  | pool base | 70.1 / 70.6 % | | 59–60 % | 43–44 % | 50–51 % | 52–55 % | 2.07 |
  | ref31_v4 | 70.1 % | | 57 % | 48 % | 52 % | 45 % | 1.96 |

  **It held on test.** F1 rose by 3–4 points against the pool base and 2 against V4, golden by 2–3 points, and recall barely dropped.
- **Cost:** about $1,600 + $222 extraction ≈ $1,820 per base, against $1,353 for V4 (+35 %).
- **Learned:**
  - Rules bite on pool-2 codes: pool-2 false codes halve with the right ones kept.
  - Rules aimed at pool 1 (the primary's neighbours in 43.x, 47.7x, 68.3x) cost as many right codes as false ones. That is about F1's break-even (k false cut must exceed 2.5 × j right lost).
  - 2.5-lite does not respond to rules: false codes fell 117 → 108, and the longer prompt destabilises its primary.

**r1 / B, structure and settings** (`rounds/r1/B/REPORT.md`).
- **On dev**, a quote per secondary plus dropping `niedrig` (`r1_B_lite_secq_m`), or V3 keeping only `hoch` secondaries (`r1_B_lite_conf`), lifted 2.5-lite's F1 39 → 45 %.
- **Test:**

  | variant | golden | F1 | precision | found |
  |---|---|---|---|---|
  | lite25_v3 | 63.4 % | 41 % | 35 % | 50 % |
  | r1_B_lite_secq_m | 61.3 % | 42 % | 39 % | 47 % |
  | r1_B_lite_conf | 63.4 % | 42 % | 78 % | 29 % |

  The gain did not hold.
- **2.5-lite's ceiling:** about 63 % golden and 41–42 % F1 on test, against 3.1's 70–74 % and 52–54 %. Its confidence can trade recall for precision (`hoch` only: precision 78 %, found 29 %), but F1 stays flat.
- **Also did not work on 2.5-lite:**
  - thinking 512: more codes, same precision, +23 % cost;
  - gated yes/no checks: lite answers them to justify its codes;
  - capping the number of codes;
  - top_k 8, snippets, pools.
- **3.1:** thinking low costs +$458 per base for no gain. Keep minimal.

**r1 / C, examples and definitions** (`rounds/r1/C/REPORT.md`).
- **Per-candidate "Abgrenzung" notes** (`rounds/r1/C/notes.json`, 29 keys, runner `run_c.py`) on top of `r1_A_pool2`.
- **They fix the neighbour confusions that rule text could not:** masonry at a Hochbau firm, 47.74.2 at a pharmacy, the 94 subclasses, 74.13 → 47.53.
- **Test, two runs each:**

  | variant | F1 | precision | found | xdiv | golden | base $ |
  |---|---|---|---|---|---|---|
  | `r1_C_notes` | **58 / 60 %** | 58 % | 58–62 % | 51–55 % | 72.7 % | 1,647 + 222 |
  | `r1_C_both` (+ ten examples) | 57 / 61 % | 57–62 % | 56–61 % | 50–52 % | 71.6 / 72.7 % | 1,791 + 222 |
  | `r1_A_pool2` | 54 % | 50 % | 58 % | 50–51 % | 72.2 / 73.7 % | 1,598 + 222 |
  | ref31_v4 | 52 % | 48 % | 57 % | 45 % | 70.1 % | 1,353 |

- **Examples add nothing on top of the notes,** at +$145 per base.
- **Notes over-fire where they are generic:** the maker sentence in 47, the Wohlfahrt clause, the generic 46/47 prefix notes. Specific, code-bound notes work.
- **2.5-lite:** the four 94.x notes lifted its golden on dev (+6/−3, one run). The other notes cost it shop documents.

**Round 1 decision.** Best 3.1 so far: `r1_C_notes`, i.e. the pool base + A's rules + C's notes.
- Test F1 52 → 59 % against V4, golden +2.6 points.
- Cost about $1,870 per base against $1,353 (+38 %).
- The gain held on test, so round 2 runs.
- **Open:** `ret31_snip10` (single list, no extraction call) still has the best test golden (74.2 %). Whether A's rules + C's notes carry over to it, at about $1,400 per base, is the main cost question for round 2.
- **2.5-lite's ceiling is about 63 % golden and 41–42 % F1 on test.** One open lead: the 94 notes.

**Round 2** (`rounds/r2/D/REPORT.md`, `rounds/r2/E/REPORT.md`, orchestrator `rounds/orch/`).

All on test:

| variant | golden | F1 | prec | found | base $ |
|---|---|---|---|---|---|
| `r2_D_snipb`: A's rules + trimmed notes on the single list `r_snip10` | 74.7 / 75.3 % | 49 / 51 % | 46–49 % | 52–53 % | 1,446 |
| `o_snippool_notes`: `r1_C_notes` recipe, pool 1 = snippet top 10, pool 2 = area codes (`data/candidates/r_snippool_*`) | 74.2 / 74.2 % | 56 / 57 % | 55–56 % | 57 % | 1,637 + 222 |
| `r1_C_notes` (for reference) | 72.7 / 72.7 % | 58 / 60 % | 58 % | 58–62 % | 1,647 + 222 |
| `ret31_snip10` (for reference) | 74.2 % | 50 % | 46 % | 55 % | 1,319 |

- **`r2_D_snipb`:** on dev +3.5 F1 over `ret31_snip10`, on test nothing. The multi gain needs pool 2.
- **`o_snippool_notes` against `r1_C_notes`:** golden +1.5, F1 −2.5 on test; on dev F1 +3, golden −0.5. The same within noise; pooled over dev and test they are equal.
- **`max_secondary` 4:** +15 false codes for 1 right one on dev. The judge fills the slot.
- **Trimming the notes:** neutral. Each generic note fixes some documents and breaks others.
- **2.5-lite with the 94 notes** (`r2_E_n94` / `n94b`): golden −2.1 / +0.5, F1 35 / 36 % against 41 % on test. Closed.

**Round 2 brought no test gain above noise.** Under the stop rule, a third round runs only on a concrete lead; the leads left are small:
- the note fixes D and E listed (46/47 retail hint, a narrow Wohlfahrt clause, 94.12 persons only, catalog slips in 94.99);
- one 94 code per association, as post-processing.

**Round 3** (`rounds/r3/F/REPORT.md`).
- F fixed C's notes against the catalog. The orchestrator's `o_final` is F's notes with "Träger" removed from 94.12.
- Equal to `o_snippool_notes` on dev and test: test golden 74.7 against 74.2 %, F1 57 / 53 against 56 / 57 %.
- Two rounds running brought no test gain: **the stop rule is met, the prompt rounds are over.**

**Final picture (test):**

| option | golden | F1 | xdiv | base $ |
|---|---|---|---|---|
| V4 (shipped) | 70.1 % | 52 % | 45 % | 1,353 |
| snippets only | 74.2 % | 50 % | 42 % | 1,319 |
| snippets + areas pool 2 + A's rules + notes (`o_snippool_notes` / `o_final`) | 74.2–74.7 % | 53–57 % | 44–52 % | ~1,860 |
| pool base + A's rules + C's notes (`r1_C_notes`) | 72.7 % | 58–60 % | 51–55 % | ~1,870 |
| 2.5-lite V3 | 63.4 % | 41 % | 42 % | 637 |

The last three 3.1 recipes are equal within noise.

## Lite rounds (2.5-flash-lite only; reference `ret25_snip10`)

**lr1** (`rounds/lr1/{P,Q}/REPORT.md`):
- **Lite's L1 gap is mostly associations (94, Abschnitt T):** it codes them by the members' trade, though the 94 code is usually offered.
- **The fix on test, golden L1 / L5:**

  | variant | what | golden L1 | golden L5 | multi main L5 | base $ |
  |---|---|---|---|---|---|
  | `ret25_snip10` | reference | 80.4 % | 64.9 % | 60.9 % | 631 |
  | `lr1_Q_k1m` | a compact prompt for a small model: a `wer` sentence first, five Merksätze, eight examples, instructions after the document | 82.5 % | **68.0 %** | 68.8 % | **545** |
  | `o_lite_k1pm` | Q's paraphrase | 83.5 % | 67.5 % | 67.2 % | 542 |
  | `lr1_P_r94` | P's router: the section field only for documents with a 94 candidate, V3 elsewhere | 83.5 % | 66.5 % | 67.2 % | 641 |

  The paraphrase replicates Q's result. Q's prompt is the new lite base.
- **Lite's F1 stays at 37–39 %** whatever the prompt. Its F1 moves ±4–7 points between paraphrases, so judge lite on two paraphrases.
- **The router pattern removes lite's jitter:** documents without the conflict keep identical answers.
- **Still wrong:**
  - associations whose areas name the members' trade (Kreishandwerkerschaft, Prüfingenieure);
  - a farm with a Hofladen coded as retail;
  - 55.x;
  - a service Verein pulled to 94;
  - sports federations pulled to 94.11.

**lr2** (`rounds/lr2/{R,S}/REPORT.md`): nothing held on test.
- **R:** routed decision fields (associations / 55.x / Hofladen) on Q's prompt.
  - Dev: golden L5 +3 on two paraphrases.
  - Test: L5 68.0 / 67.0 against 68.0; L1 +1.5 / +3.
- **S:** primary-keyed secondary filters (associations, clubs, schools, shops, hotels, restaurants).
  - Dev: F1 +5.4 / +3.9.
  - Test: +0.4 / +0.6.
- **Every prompt-side lever for lite's secondaries has now failed:** rules, gates, confidence, offers lists, notes, caps, filters.

**2.5-lite's final picture (test):**
- `lr1_Q_k1m`: golden L1 82.5, L2 80.9, L3 75.8, L4 70.6, L5 68.0 %; F1 39 %; $545 per base.
- `ret31_snip10` (3.1), for comparison: golden L1 88.1, L5 74.2 %; F1 50 %; $1,319 per base.
- **The only lite change that survived test** is Q's compact prompt ("wer" sentence, five Merksätze, eight examples).
- **Pattern:** lite's dev gains from selective fixes (routes, filters, notes) never survived test, while the whole-prompt rewrite did. Dev has too few documents per error family for fixes aimed at specific families.
