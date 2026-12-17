# r1 / C — examples and definitions: notes

Bases: 3.1 `r1_A_pool2` (A's winner: V4 + typed bullets + pool-2 test, pools
10 + 3, `retrieval/run_pools.py`), compared with it and `ret31_pool10p3v2`.
2.5-lite: `lite25_v3` (V3, areas_first, baseline top 10, `harness/run.py`).
Budget $3 (agent `r1-C`). Free tool: `compare.py VARIANT...` (per-site codes
with +/- marks, TP / FP / miss totals).

## 1. Error analysis (before any paid run, no API cost)

Counts on multi dev (87 further activities, compare.py):

| run | TP | FP | miss | main ok |
|---|---|---|---|---|
| ret31_pool10p3v2 | 57 | 65 | 30 | 81 |
| ..._rep | 62 | 62 | 28 | 78 |
| r1_A_pool2 | 51 | 39 | 36 | 81 |
| r1_A_pool2_rep | 51 | 40 | 36 | 81 |
| lite25_v3 | 53 | 117 | 42 | 62 |

### 3.1 (r1_A_pool2): FPs left in both runs, by neighbour type

- **Sub-trade / neighbour of the primary in the same group** (catalog
  `umfasst` already covers it): Hochbau 41.00.1 + Maurer 43.91.0;
  Dachdecker 43.41.1 + Zimmerei 43.41.2; Zimmerei + 16.23.0 / 16.27.0 /
  43.23.0; Stahlbau 25.11.0 + 25.53.0; Kabel 27.90.0 + 27.32.0;
  Werbeagentur 73.11.0 + Grafikdesign 74.12.0; Make-up 96.22.0 + Friseur
  96.21.0; Ingenieurbüro 71.12.1 + 71.12.2.
- **Same activity, other object**: Hausverwaltung 68.32.1 + 68.32.2
  (Wohn / Gewerbe); Kita 85.10.2 + Krippe 85.10.1 (two sites); firma-0534 Pkw
  95.31.3 beside Lkw 95.31.4.
- **Product group of one shop**: Apotheke 47.73.0 + 47.74.2; Drogerie
  47.75.0 + 18.12.0; Bäckerei 10.71.0 + 47.24.0 (one run).
- **Wrong subclass of a real activity**: bowling 93.29.9 (gold 93.11.0),
  brewery tour 93.29.9 (96.23.0), rental 77.39.9 (77.22.0).
- Association extras still there: firma-0293 82.30.0, firma-0274 85.59.2; Fahrschule
  first-aid 85.59.9.
- **Main code wrong in all 4 runs**: firma-0020 65.12.2 (insurers' association,
  gold 94.11.0), firma-0154 69.10.1 (gold 94.12.0),
  firma-0344 68.31.1 vs 68.32.1, firma-0191 / firma-0308 74.13.0 vs
  47.53.0, firma-0220 88.99.9 vs 94.99.9 (3 of 4), firma-0577 88.99.1 vs
  94.99.2.

### Golden (primary) errors, stable across the four 3.1 runs

Dev golden has 44 association (94) and 23 accommodation (55) documents.
Of ~34 wrong primaries per 3.1 run, the biggest families are neighbour
confusions that a definition can decide:

- **94 ↔ 94 (6 per run)**: firma-0432, firma-0613, firma-0347 (gold
  94.99.9) → 94.11.0; firma-0392 (94.99.2) → 94.11 / 94.12;
  firma-0036 (94.11.0) → 94.12.0; firma-0478 (94.99.9) → 94.20.
  Plus association coded by the topic: firma-0498 → 71.20.0,
  firma-0363 → 85.59.9.
- **55 ↔ 55 (4 per run)**: Hotel garni → 55.10.1; Gasthof → 55.10.4;
  Ferienzimmer / -wohnung → Pension 55.10.4 (two sites).
- **Manufacturing vs retail**: Fleischerei / Muster-Schlachthof (10.13.9) →
  47.22.0 / 10.11.9.
- Single: Imbiss 56.11.3 → 56.11.2; Sportunterricht 85.51.0 → Fitness
  93.13.0; car dealer 47.81.1 → 46.71.1; Landschaftsarchitekt 71.11.4 →
  81.30.1.

### 2.5-lite (lite25_v3)

- 117 FP: mostly 2–3 alternative codes for the same activity (Kita 85.10.1
  + 85.10.3, Tierarzt 75.00.1 + 75.00.9, Hotel 55.10.1 + 55.20.2, Abwasser
  37.00.1 + 37.00.2), associations coded by members' trade (firma-0102
  → 25.40.x, firma-0097 → 24.10.0, firma-0020 → 65.x, firma-0154 → 69.10.1) and
  two 94 codes side by side (firma-0258, firma-0152, firma-0189).
- Golden: 59 wrong; 94 is the largest family (~17: 94 ↔ 94, 94 → trade,
  94 → KEINER), 55 ↔ 55 the second (5).

### Hypothesis

The catalog text of each candidate is already in the prompt (Umfasst /
Umfasst NICHT, up to 900 / 700 chars), but the separating criterion is
buried or missing (e.g. 94.11 vs 94.12 is "members are firms vs members are
persons of a profession"; 55.10.x differ by one clause). Short definitions
that state only the separating criterion of each confused family should
(a) fix primaries in 94 and 55 (golden, where most stable errors are) and
(b) cut same-group FPs (sub-trade, same activity / other object, product
group) where A's rules failed. Few-shot examples built from the error types
(invented, not dev text) show the pattern "one activity, one code" in
concrete form; 3.1 at minimal thinking may follow an example more than a
rule.

Plan (3.1, all on top of `r1_A_pool2.txt`):
1. `r1_C_defs`: + a block "ABGRENZUNG ÄHNLICHER CODES" (94, 46/47 and
   maker-vs-shop, 41/43 sub-trades, same activity other object, 55/56,
   73/74, 85).
2. `r1_C_shots`: + invented contrastive examples (one per error type).
3. Possibly `r1_C_notes`: the same definitions attached to the candidate
   entry of the code they concern (own runner, one judge call; production
   = a static dict of notes per code).
Multi dev first; golden for the promising ones; `_rep` for the pick.
2.5-lite: `r1_C_lite_defs` = V3 + a shorter definitions block (94 family,
55 family, one code per activity).

## 2. Experiments

### C1 `r1_C_defs` (multi + golden dev, $0.65 paid)

`r1_A_pool2.txt` + `block_defs.txt` (4.7k chars) before KANDIDATEN.

    r1_C_defs       golden 83.3 % (+5/-3 vs ret31_pool10p3v2; +6/-6 vs r1_A_pool2)
                    found 62 %  prec 57 %  F1 60 %  xdiv 52 %  main 81 %  codes 1.90  base $1,999 (+222)
    r1_A_pool2      83.3 / 84.2 %   found 59  prec 57 / 56  F1 58 / 57  main 79   base $1,603
    ret31_pool10p3v2 82.3 / 79.8 %  found 66 / 68  prec 47 / 50  F1 55 / 58  base $1,478

Counts (compare.py): TP 54 FP 40 miss 33 main_ok 83 (A: 51 / 39-40 / 36 / 81).
- Fixed vs both A runs: firma-0029 43.91.0, Apotheke 47.74.2, firma-0440
  74.12.0 (and gains 73.30.0), firma-0191 + firma-0308 main 74.13.0 ->
  47.53.0 (the Raumausstatter line), firma-0445 main 77.22.0, firma-0336 Krippe,
  firma-0293 82.30.0, firma-0287 77.22.0.
- New FPs (some noise): tischlerei 16.23.0 + 43.34.2, firma-0466 82.30.0,
  firma-0573 47.69.9 + 18.12.0, firma-0595 95.24.0, firma-0027 56.30.3; makeup main
  flipped to 96.21.0; firma-0504 -> 93.19.0 (the "Sport: Verband 93.19.0" line
  misread; 94.12 not offered).
- Still there: Dachdecker 43.41.2, Zimmerei 16.23 / 16.27, Krippe 85.10.1 at
  firma-0454, firma-0344 68.32.2, firma-0071 85.59.9, firma-0597 18.12.0.
- Golden: fixed firma-0301 (46 -> 47.81.1), firma-0518 (47.22 ->
  10.13.9), firma-0432 (94.11 -> 94.99.9), firma-0392 (-> 94.99.2),
  firma-0036 (94.12 -> 94.11). Not fixed: all four 55.x documents
  (the texts are genuinely ambiguous: name says Pension / Hotel, content
  says Ferienwohnung / Frühstück), firma-0613, firma-0347. New wrong:
  firma-0046 56.11.5 -> 56.11.4, firma-0091 01.45 -> 10.51 (maker rule
  over-applied), firma-0427.example, firma-0403, firma-0394 (the last two also
  wrong in a base run: noise).
- Not fixable here: firma-0020 (94.11 not offered), firma-0154 (94.12 only in
  pool 2, which the primary cannot use), dgbmt / firma-0504 (94.12 not offered).
- Cost: +4.7k chars = +$0.0004 per doc = **+$400 per base** (1,603 ->
  1,999). Too expensive for +2 F1. Next: the same definitions attached only
  to the candidate entries they concern (runner), and examples.

### C2 `r1_C_notes` (multi dev, $0.185) — runner `run_c.py --notes notes.json`

`r1_A_pool2.txt` + one sentence in rule 4 ("Abgrenzung" lines take
precedence over the title). The runner appends "Abgrenzung: <one sentence>"
to every candidate entry whose code or prefix is in `notes.json` (29 keys,
the content of block_defs as per-code notes). One judge call; production =
a static dict next to the descriptions.

    r1_C_notes  found 61 %  prec 59 %  F1 60 %  xdiv 53 %  main 80 %  codes 1.86  base $1,643 (+222)
    counts: TP 54  FP 37  miss 34  main_ok 82

Same F1 gain as C1 at +$40 per base instead of +$400. Fixed vs A:
firma-0029 43.91, Apotheke 47.74.2, firma-0440 74.12 (+73.30 found),
firma-0191 + firma-0308 main 47.53.0, firma-0071 85.59.9, firma-0445 main,
firma-0287 77.22.0, zimmerei 16.12.0 found again, firma-0251 58.13.0. New:
firma-0557 main 93.12 -> 85.51.0, firma-0040 25.51.0 -> 25.53.0 (the 25.53 note
names "Lohnbearbeitung", which the coater offers), firma-0595 95.24.0,
firma-0344 + 68.31.2.

### C3 `r1_C_shots` (multi dev, $0.196)

`r1_A_pool2.txt` + `block_shots.txt` (1.7k chars, ten invented contrastive
examples, end of MEHRERE CODES).

    r1_C_shots  found 64 %  prec 60 %  F1 62 %  xdiv 55 %  main 75 %  codes 1.89  base $1,744 (+222)
    counts: TP 56  FP 38  miss 31  main_ok 77

Best F1 so far, but the main code drops 4: firma-0416 94.20 -> 94.12, firma-0564
94.99.9 -> 94.12, firma-0575 -> 94.12 (the medical-society example
pulls associations to 94.12 without the definitions), firma-0336 Krippe
main, firma-0378, firma-0191. Fixed: firma-0029, Apotheke, firma-0440, firma-0293
82.30, firma-0445, firma-0289 (26.11.9 found), firma-0519 96.23.0 found, firma-0593
85.59.9 found, hie main. Next: C4 = shots + notes (the notes carry the 94
definitions that should stop the 94.12 drift).

### C2 golden `r1_C_notes` ($0.353)

    r1_C_notes golden 83.3 %  (+9/-7 vs ret31_pool10p3v2, +8/-8 vs r1_A_pool2)

### C4 `r1_C_both` (multi $0.201 + golden $0.384) — runner `run_c.py --notes notes.json`

`r1_C_shots.txt` + the rule-4 sentence, plus the per-candidate notes.

    r1_C_both  golden 82.8 % (+6/-5 vs ret31_pool10p3v2, +6/-7 vs r1_A_pool2)
               found 61 %  prec 60 %  F1 60 %  xdiv 53 %  main 83 %  codes 1.83  base $1,800 (+222)
    counts: TP 52  FP 35  miss 34  main_ok 85

The notes stop the shots' 94.12 drift (main 75 -> 83, best of all runs) and
give the best precision, but lose the shots' extra recall.

### C2 repeat `r1_C_notes_rep` (multi $0.108)

    r1_C_notes_rep  found 60 %  prec 57 %  F1 58 %  xdiv 51 %  main 80 %  codes 1.90
    counts: TP 54  FP 41  miss 35  main_ok 82

Two-run mean of notes: F1 59 vs A's 57.5 and base's 56.5 — within noise.

### L1 `r1_C_lite_notes` (2.5-lite, multi $0.074) — `run_c.py --single --notes notes.json`

V3 + rule-4 sentence + the per-candidate notes.

    r1_C_lite_notes  found 46 %  prec 30 %  F1 37 %  xdiv 37 %  main 60 %  codes 2.65  base $653
    lite25_v3        found 52 %  prec 31 %  F1 39 %  xdiv 43 %  main 60 %  codes 2.64  base $640
    counts: TP 52 FP 119 (v3: 53 / 117)

No effect on 2.5-lite's secondary codes (still 2.65 per site). Golden run
below checks whether the 94 / 55 definitions help its primary.

### C4 repeat `r1_C_both_rep` (multi $0.146)

    r1_C_both_rep  found 60 %  prec 66 %  F1 63 %  xdiv 52 %  main 81 %  codes 1.75
    counts: TP 52  FP 27  miss 35  main_ok 83

Two-run mean of r1_C_both: found 60.5, prec 63, F1 61.5, main 82, codes
1.79 — vs r1_A_pool2 (two runs) 59 / 56.5 / 57.5 / 79 / 1.85 and the base
67 / 48.5 / 56.5 / 77.5 / 2.18. Golden (one run) 82.8 % (+6/-7 vs A,
+6/-5 vs ret31_pool10p3v2). No golden repeat: budget.

Fixed in both C4 runs and in neither A run: firma-0029 43.91.0, Apotheke
47.74.2, firma-0440 74.12.0 (and 73.30.0 found), firma-0071 85.59.9, firma-0381
56.21.0; main fixed: firma-0191 + firma-0308 47.53.0, firma-0526
96.99.3, firma-0577 94.99.2; found: firma-0287 77.22.0, firma-0251 58.13.0.
Lost in both: firma-0416 main 94.20 -> 94.12, firma-0235's catering 56.21.0 (true),
firma-0522 47.25.0 -> 47.11.1, firma-0595 95.24.0 back, firma-0132 main.
Still in all runs: Dachdecker 43.41.2 (the note on 43.41.2 did not stop it),
Zimmerei 16.23.0 / 43.23.0, firma-0344 68.32.2, Krippe at firma-0454,
firma-0597 18.12.0, firma-0020 (94.11 not offered).

### C3 golden `r1_C_shots` ($0.373)

    r1_C_shots golden 81.3 % (+5/-7 vs ret31_pool10p3v2, +5/-9 vs r1_A_pool2)

Fails the golden rule against A (and is -1.0 vs the base). Without the 94
definitions the examples push associations to 94.12 (firma-0416, firma-0564,
firma-0036, firma-0478) and 94.11 (firma-0471).

### Golden side effects of the definitions (3.1, free reading)

- Fixed by defs / notes: firma-0518 + firma-0576 10.13.9,
  firma-0432 94.99.9, firma-0392 94.99.2,
  firma-0036 94.11.0, firma-0301 47.81.1 (defs only).
- Introduced: firma-0433 88.99.9 -> 94.99.9 (the "Dachverbände der
  Wohlfahrt" clause applied to a service-running Kreisverband),
  firma-0091 01.45 -> 10.51 and firma-0147 56.11.4 -> 10.71 (the maker
  sentence in the generic 47 note), firma-0471 93.19 -> 94.11,
  firma-0427.example 60.31 -> 58.13 (all three C prompts; unclear why).
- So the generic 46 / 47 notes and the maker sentence hurt; the 94 and
  per-code notes help.

### L1 golden `r1_C_lite_notes` ($0.141) and L2 `r1_C_lite_n94` (golden only, $0.113)

    r1_C_lite_notes  golden 70.0 %  +6/-8 vs lite25_v3 (70.9 %)
    r1_C_lite_n94    golden 72.4 %  +6/-3 vs lite25_v3            (only the four 94.x notes)

- lite_notes fixed five 94 primaries (firma-0080, firma-0409, firma-0199, firma-0126,
  firma-0513: association coded by trade or 94.99 instead of 94.11)
  but lost eight to the generic 46 / 47 notes (firma-0150, firma-0610,
  firma-0014, firma-0491, firma-0291, firma-0022 ...).
- n94 keeps the 94 fixes (+ firma-0613, firma-0091) and loses three
  shop documents (firma-0014, firma-0491, firma-0022; not 94-related, likely the
  prompt-change jitter A saw on 2.5-lite). No multi run (budget): the
  secondaries are expected unchanged (lite_notes: 2.65 codes/site).

Total r1-C spend: $2.93 of $3 (ledger).
