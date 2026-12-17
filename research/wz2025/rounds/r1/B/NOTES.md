# r1 / B notes (structure and settings; 2.5-lite ceiling)

## 0. Free analysis of existing results (no spend)

`python research/wz2025/rounds/r1/B/analyze.py lite25_v3 ret25_snip10 ref31_v4 ret31_pool10p3v2`
plus an ad-hoc split by "gold has further activities or not" (dev, 103 multi sites).

- Gold: 58 of 103 sites have **no** further activity; 45 have 1-4 (87 in all).
- lite25_v3 gives secondaries on **87 of 103** sites: 42 of the 58 single-activity
  sites get at least one secondary (67 false secondaries there), 45 of 45
  multi sites (50 false, 47 right). 117 false secondaries vs 42 misses.
  3.1 pool base: 27 of 58 single sites get secondaries (34 false).
- lite's precision is flat by position (pos1 31 %, pos2 30 %, pos3 36 %) and
  by division (same 35 %, other 29 %): **truncation cannot help**
  (cap 1: F1 29 %, cap 2: 35.5 %, cap 3: 38.9 %). Dropping same-division
  secondaries: 31 %. So `max_secondary` 1/2 is predicted to lose; the lever
  is the decision "is there a second business at all".
- Main-code errors: 40/103 wrong on multi; in 13 of them the gold main sits
  among our secondaries.
- Typical lite false secondaries (errors.py --kind fp): sub-trades of one
  trade (Hochbau -> 43.99.9/43.32.2/43.42.9; Tischlerei -> 16.25/31.00/46.83;
  Stahlbau -> 33.20/25.53/25.12), own-product sale by a manufacturer
  (Bäckerei -> 47.24), sibling codes for the same service (Make-up -> 96.21,
  96.99.9), add-ons (antique dealer restoration 95.24, dealer wholesale
  46.71), school -> 88.91.1/85.59.9, upstream/downstream guesses (heating
  installer with PV -> 35.12.1, 26.11.1).
- Already measured by the retrieval step (no need to rerun): candidates
  `r_snip10` (ret25_snip10: golden 74.4 %, F1 35 %), `top_k` 8 (ret25_snip8:
  72.4 %, F1 39 %), merged areas, pools: F1 36-39 %. Candidates do not move
  lite's F1.

## Plan

1. `r1_B_lite_gate` (own runner `run_b.py`): V3 prompt rewritten as a decision
   procedure + a new answer format. The secondaries become `weitere_bereiche`,
   each with two checks answered before its code (`eigenes_angebot` ja/nein,
   `teil_der_haupttaetigkeit` ja/nein) and a global `anzahl_geschaefte`
   (eine / mehrere). Post-processing keeps a code only when the checks pass.
   Raw answers are logged to `raw/`, so other gate policies can be scored
   offline for free. One call per document: production-viable.
2. `r1_B_lite_tb512`: lite25_v3 with thinking_budget 512 (settings only).
3. Depending on 1/2: prompt-only procedure, thinking on the gate, 1024.
4. 3.1: `r1_B_pool_low` = ret31_pool10p3v2 with thinking_level low.

## Experiment log

### E1 `r1_B_lite_gate` (run_b.py --gate checks), $0.24

V3 rewritten as a 4-step procedure ("Normalfall eine", two checks per further
area before its code, list of typical "teil der Haupttätigkeit" cases,
Bäckerei example) + gated schema (geschaeftsbereiche, primary, anzahl_geschaefte,
weitere_bereiche[bereich, zitat, eigenes_angebot, teil_der_haupttaetigkeit, code]).

    r1_B_lite_gate   67.5%  203  +8/-15 | 39%  42%  41%  32%  65%  1.80 | 0.00076  720
    lite25_v3        70.9%  203         | 52%  31%  39%  43%  60%  2.64 | 0.00067  640

- Codes per site drop to the annotators' 1.80, precision 31 -> 42 %, but
  recall 52 -> 39 %: F1 +2 only. Golden -3.4 (+8/-15, not significant, but
  outside the 1-point rule): the rewritten prompt reshuffles lite's primary
  (associations 94.11 -> 94.99.9, Zahnarzt -> Facharzt, Makler -> Versicherung).
- **The checks do not discriminate** (gate_sim.py): of 197 areas, 172 are
  answered eigenes_angebot=ja / teil=nein, right or wrong (Grundschule AGs,
  Fahrschule Erste-Hilfe-Kurs, Restaurant "Bar" all pass). Policies checks /
  count / both / offer / none all give F1 40.6-41.3 %. The gain came from the
  prompt making lite list fewer areas, not from the flags. Lite answers its
  own checks sycophantically.

### E2 `r1_B_lite_tb512` (thinking_budget 512, V3 unchanged), $0.26

    r1_B_lite_tb512  70.0%  203   +4/-6 | 49%  30%  37%  37%  56%  2.86 | 0.00083  789

- Thinking does not help lite: more codes (2.86), same precision, F1 -2,
  golden -0.9, +23 % cost. 1024 not worth trying.

### Free finding: lite's own secondary confidence separates right from wrong

From the raw tb512 answers (V3 format logs each secondary's `confidence`):
precision of secondaries by self-confidence: hoch 34/52 = 65 %, mittel
26/106 = 25 %, niedrig 6/48 = 13 %. Keeping only `hoch` secondaries
(conf_sim.py): found 32 %, prec 65 %, F1 43.1 % (from 37.5 %), 1.39 codes;
`>= mittel`: F1 41.2 %. A post-filter on the stored `self_confidence` leaves
the primary untouched by construction. Next: rerun lite25_v3 unchanged with
raw logging + the filter (`--sec-floor`), to measure it on the real base.

### E3 `r1_B_lite_conf` (lite25_v3 unchanged + `--sec-floor hoch`), $0.21

    r1_B_lite_conf   70.9%  203   +0/-0 | 34%  64%  45%  25%  60%  1.40 | 0.00067  640

- Unfiltered raw reproduces lite25_v3 exactly (found 52 %, prec 31 %, F1
  38.9 %, 2.65 codes): 2.5-lite at temperature 0 is deterministic here, so
  the golden primary is identical (+0/-0) and the cost too.
- Secondary precision by self-confidence on this base: hoch 27/43 = 63 %,
  mittel 21/82 = 26 %, niedrig 5/49 = 10 %. Not explained by candidate rank
  or division (hoch r1-3 65 % vs r4+ 60 %; mittel r1-3 32 % vs r4+ 20 %).
- Offline alternatives (same raw, free): >= mittel F1 42.7 %; hoch + mittel
  in another division 43.0 %; hoch + mittel at rank 1-3 44.1 %; hoch + first
  mittel 42.8 %. Plain `hoch` is best and simplest.
- **F1 39 -> 45 % at the same golden and cost.** Codes per site 1.40 (below the
  annotators' 1.8): recall is now the weak side.

### E4 `r1_B_lite_conf2` (V3 + one closing line defining secondary confidence), $0.07 (multi only)

Added under AUSGABE: "`confidence` je Sekundärcode: `hoch` nur, wenn die
Website den Bereich ausdrücklich als eigenes Angebot an Kunden führt ...".

    unfiltered: found 48 % prec 28 % F1 35.4 %, 2.81 codes
    hoch:       found 24 % prec 62 % F1 34.8 %, 1.28 codes

- Worse on both: telling lite what `hoch` means makes it use `hoch` less for
  right codes and adds more codes overall. Dropped; golden not run.

### E5 3.1 `r1_B_pool_low` (ret31_pool10p3v2, thinking_level low), $0.64

    r1_B_pool_low         81.3%  203   +5/-7 | 62%  47%  53%  54%  75%  2.14 | 0.00204  1936
    ret31_pool10p3v2      82.3%  203         | 66%  47%  55%  59%  79%  2.17 | 0.00156  1478
    ret31_pool10p3v2_rep  79.8%  203   +0/-5 | 68%  50%  58%  61%  76%  2.19 | 0.00155  1476
    r1_B_pool_min (multi rerun, logged)  -  | 67%  50%  57%  58%  77%  2.17 | 0.00155  1471

- low: ~383 thinking tokens per document, list price +31 % ($1,936 vs
  $1,478 per base, plus $222 extraction either way). Golden between the two
  minimal runs, F1 53 % below all three minimal runs (55 / 58 / 57).
  **No gain for +$458 per base.** Single run; not repeated because nothing
  points to a gain (the minimal runs' spread is 55-58 F1).
- The secondary-confidence filter does **not** help 3.1: on the minimal
  rerun hoch-only gives F1 56.0 % vs 57.4 % unfiltered; on low 53.8 vs
  53.0 %. 3.1 already keeps its doubtful secondaries out.

### E6 filter on other candidate sets (multi only), $0.14

`r1_B_lite_snip_conf` (r_snip10, = ret25_snip10 + hoch) and
`r1_B_lite_pool_conf` (r_pool8p3v2 two pools, = ret25_pool8p3v2 + hoch).

    snip10:  all F1 35.3 %  >=mittel 36.0 %  hoch 29.7 % (found 21 %, prec 53 %)
    pool8p3: all F1 35.7 %  >=mittel 38.3 %  hoch 38.2 % (found 30 %, prec 53 %)

- hoch-only is **not robust**: +6.0 (baseline), +5.6 (tb512), +2.5 (pool),
  -5.6 (snip10). Dropping only `niedrig` is positive on every set
  (+0.7 ... +4.3). Golden not run (primary unchanged vs the retrieval runs).

### E7 `r1_B_lite_evfirst` (primary_evidence before primary_code) + hoch, $0.21

    r1_B_lite_evfirst  68.5%  203  +4/-9 | 34%  71%  46%  23%  57%  1.42 | 0.00067  639

- F1 46 % (hoch; unfiltered 37.1 %, >= mittel 41.4 %) but golden -2.4: fails.

### E8 `r1_B_lite_k8_conf` (top_k 8, baseline) + hoch, $0.19

    r1_B_lite_k8_conf  68.5%  203  +3/-8 | 25%  58%  35%  21%  57%  1.36 | 0.00062  587

- golden -2.4, F1 35 % (unfiltered 35.7 %). top_k 8 loses on both.

### E9 `r1_B_lite_secq` / `r1_B_lite_secq_m` (verbatim `zitat` before each secondary code), $0.30

Schema only (run_b.py --sec-quote): secondary items become {zitat, code,
confidence}; V3 prompt unchanged. `_m` = the same with --sec-floor mittel
(drop `niedrig`); identical raw answers (deterministic), so both lines are real.

    r1_B_lite_secq     70.9%  203  +4/-4 | 33%  56%  42%  23%  63%  1.47 | 0.00070  665   (hoch)
    r1_B_lite_secq_m   70.9%  203  +4/-4 | 48%  42%  45%  39%  63%  2.15 | 0.00070  665   (>= mittel)
    unfiltered (offline):                  49%  37%  42.5%            2.38

- The quote alone lifts F1 38.9 -> 42.5 % (fewer codes, 2.38). Part of the
  mechanism: lite more often spends a secondary slot on its own primary
  code (55 slots vs 39), which parse_verdict drops.
- Golden 70.9 % both ways (+4/-4): a schema change after the primary still
  flips a few primaries but nets zero.
- Bootstrap over the 103 multi sites, F1 difference vs lite25_v3 (2000
  resamples): secq_m +6.3 [+0.6, +12.0], P(>0) 0.99; conf hoch +6.0
  [-3.0, +14.6], 0.91; conf >= mittel +3.8 [+0.1, +7.3], 0.98.

## Spend

r1-B ledger total after E9: $2.38 of $3 (paid; list prices on the board).

## Conclusions

- 2.5-lite's precision problem is not fixed by settings: thinking 512 (F1 37),
  top_k 8 (35), r_snip10 / pools (35-36) all leave ~2.7 codes per site at
  ~30 % precision.
- A prompt rewrite (procedure + checks) halves the excess codes but moves the
  golden primary by -3.4; lite's self-checks (ja/nein flags) do not
  discriminate.
- What works without moving the primary: lite's own **secondary confidence**
  as a post-filter (hoch 63-71 % precise, niedrig ~10 %), and a **quote per
  secondary** in the schema. Best dev line: `r1_B_lite_secq_m`, F1 45 %
  (+6), precision 42 %, 2.15 codes, golden 70.9 % (+4/-4), +$25 per base.
- 3.1 thinking low on the pool base: golden 81.3 %, F1 53 %, +$458 per base.
  Not worth it. The confidence filter does not help 3.1.
