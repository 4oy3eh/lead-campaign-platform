# r2 / E notes: 2.5-lite, last try

Agent r2-E, budget $2. Reference `lite25_v3` (V3, areas_first, baseline top 10).
Runner `run_e.py` (this folder): `harness/run.py` single list + C's per-candidate
notes (imported from `rounds/r1/C/run_c.py`, unchanged) + B's `--sec-quote` /
`--sec-floor` (imported from `rounds/r1/B/run_b.py`, unchanged; raw answers are
logged to `raw/` in THIS folder by re-pointing `run_b.RAW`). One judge call per
document; the floor is post-processing of the stored self-confidence.

## Starting point (dev, from the board)

| variant | golden | vs ref | found | prec | F1 | codes | base $ |
|---|---|---|---|---|---|---|---|
| lite25_v3 | 70.9 % | — | 52 % | 31 % | 39 % | 2.64 | 640 |
| r1_B_lite_conf (hoch only) | 70.9 % | +0/−0 | 34 % | 64 % | 45 % | 1.40 | 640 |
| r1_B_lite_secq_m (quote + ≥mittel) | 70.9 % | +4/−4 | 48 % | 42 % | 45 % | 2.15 | 665 |
| r1_C_lite_n94 (golden only) | 72.4 % | +6/−3 | – | – | – | – | 648 |

Test (orchestrator): v3 63.4 / F1 41; secq_m 61.3 / 42; conf 63.4 / 42. B's dev +6 F1 → ~+1 on test.

## Analysis before the runs (free)

- n94 vs v3 golden dev (`gdiff.py`): wins firma-0409, firma-0199, firma-0126, firma-0613,
  firma-0513 (all 94) + firma-0091; losses firma-0014, firma-0491,
  firma-0022 (non-94 jitter of a changed prompt).
- Remaining 94 golden errors are mostly retrieval: 94.x not among the 10
  baseline candidates for firma-0266, firma-0252, firma-0498, firma-0210,
  firma-0124, firma-0410, firma-0211, firma-0036. Offered but missed:
  firma-0080 (rank 9, coded 55.10.1), firma-0226 (rank 2, coded 90.11.2),
  firma-0202 (rank 10), firma-0392 (94.12 instead of 94.99.2),
  firma-0363, firma-0242, firma-0327 (KEINER although 94.92.0 at rank 5).
- C's 94.99 note has two factual slips against the catalog: Verbraucher is
  94.99.3 (not .9), Jugendorganisationen 94.99.4 is missing. And the
  "Dachverbände von Wohlfahrt, Kirchen und Kommunen" clause over-fired on 3.1
  (firma-0433 88.99.9 → 94.99.9).
- Multi dev: lite often gives two or three 94 codes to one association
  (firma-0258, firma-0152, firma-0189, firma-0564); the note "Ein Verband bekommt nur
  einen Code aus 94" may cut those false secondaries.

## Plan (max 4 variants; ~$0.20 each for golden + multi dev)

1. `r2_E_n94` — V3 + notes94 (C's `r1_C_lite_notes.txt` template), raw logged.
   Golden should reproduce `r1_C_lite_n94` (deterministic). Multi is new.
   Offline: floors ≥mittel / hoch simulated from the raw log (free).
2. `r2_E_n94_hoch` — 1 + `--sec-floor hoch` (B's `conf` filter).
3. `r2_E_n94_secq_m` — 1 + `--sec-quote --sec-floor mittel` (B's secq_m).
   Raw log gives the free hoch / no-floor simulation of the quote format.
4. Maybe `r2_E_n94b_*` — corrected 94 notes (94.99.3/.4, no Wohlfahrt clause,
   + 93.19.0 sports associations) with the best post-processing of 1–3.

Scepticism: dev ±7 golden points, B's +6 F1 shrank to +1 on test. A variant
counts only if golden ≥ ref − 1 paired and F1 gain is well beyond the
bootstrap interval.

## Log

### E1 `r2_E_n94` (golden $0.139, multi $0.072)

    r2_E_n94   golden 72.4 %  +6/-3 vs lite25_v3 | found 49 %  prec 33 %  F1 40 %  xdiv 39 %  main 60 %  codes 2.55 | base $648

- Golden reproduces `r1_C_lite_n94` exactly (72.4 %, +6/−3): 2.5-lite at T=0
  is deterministic across sessions.
- Multi: secondaries barely change (2.55 codes vs 2.64), F1 +0.9.
- `sim.py` (free, from the raw log; it reproduces stored results exactly,
  checked on B's `r1_B_lite_conf` raw = plain V3):

      r2_E_n94   all       found 49 % prec 33 % F1 39.8 %  vs v3 +0.9 [-3.9, +5.6]   sec/site 1.57
      r2_E_n94   >=mittel  found 45 % prec 37 % F1 40.5 %  vs v3 +1.6 [-3.7, +6.7]   sec/site 1.23
      r2_E_n94   hoch      found 28 % prec 62 % F1 38.3 %  vs v3 -0.6 [-9.8, +8.8]   sec/site 0.39
      (V3 itself:  >=mittel 42.7 % (+3.8), hoch 44.9 % (+6.0))

  The `hoch` filter that gave V3 +6.0 gives n94 −0.6: one changed note moves
  lite's confidence labels enough to swing the filter by 6–7 points. More
  evidence that the confidence filter is not a stable lever. A paid
  `r2_E_n94_hoch` run is therefore skipped (its multi numbers are the sim
  line above, its golden is E1's by construction).

### E2 `r2_E_n94_secq_m` (golden $0.144, multi $0.075) — n94 + quote + ≥mittel

    r2_E_n94_secq_m  golden 70.9 %  +6/-6 | found 46 %  prec 42 %  F1 44 %  xdiv 39 %  main 62 %  codes 2.10 | base $673
    sim: all 39.4 % (+0.5) | >=mittel 43.8 % (+4.9 [-1.7, +10.9]) | hoch 39.3 % (+0.4)

- The quote schema re-shuffles golden primaries (+6/−6): the 94 gain is kept
  (28/44 on 94 docs) but other documents lose (116/159 vs 120). B's secq_m
  F1 (45.2 %) is reproduced, not improved: the notes and the quote do not stack.

### E3 `r2_E_n94b` (golden $0.140, multi $0.073) — corrected 94 notes (`n94b.json`)

    r2_E_n94b  golden 72.4 %  +7/-4 | found 49 %  prec 30 %  F1 38 %  xdiv 38 %  main 63 %  codes 2.67 | base $654
    sim: all 37.7 % (−1.2) | >=mittel 40.1 % (+1.2) | hoch 38.2 % (−0.7)

- Fixed firma-0080 (55.10.1 → 94.11.0, the "not the members' trade" sentence); lost
  firma-0432 (→ 88.99.9) although its note names Wohlfahrt Dachverbände.
  firma-0226 (90.11.2) and firma-0242 (71.12.2) stay wrong. Equal to n94 within noise.

### E4 `r2_E_n94b_zw` (golden $0.139, multi $0.073) — n94b + "im Zweifel keinen Sekundärcode"

    r2_E_n94b_zw  golden 71.9 %  +7/-5 | found 49 %  prec 32 %  F1 39 %  xdiv 40 %  main 61 %  codes 2.55 | base $654
    sim: all 39.1 % (+0.2) | >=mittel 43.1 % (+4.2 [-1.1, +9.0]) | hoch 37.0 % (−1.9)

- Hypothesis: V3's top rule "im Zweifel einen Code vergeben" licenses doubtful
  secondaries; scoping it to the primary should cut them. Result: secondaries
  per site 1.69 → 1.56, precision 30 → 32 %. Lite ignores it, like A's rules.
- 14 golden documents flip between n94b and n94b_zw from a 5-line change.

### Free analyses

- Golden split by family (dev, 44 docs with gold 94.x, 159 others):

      lite25_v3        94: 24/44  other: 120/159
      r1_C_lite_notes  94: 29/44  other: 113/159
      r2_E_n94         94: 29/44  other: 118/159
      r2_E_n94_secq_m  94: 28/44  other: 116/159
      r2_E_n94b        94: 29/44  other: 118/159
      r2_E_n94b_zw     94: 26/44  other: 120/159
      (no notes: r1_B_lite_secq_m 24/120, tb512 27/115, A_lite_rules 26/111)

  The 94 notes give a systematic +2…+5 on association documents
  (firma-0199, firma-0126, firma-0513, firma-0613 fixed in 3–4 of 4 runs); every
  prompt change costs 0–7 elsewhere (jitter, mostly shop documents).
- Secondary precision by relation to the primary (v3 / n94): same 4-digit
  class 37–47 %, same division ~31 %, other division ~30 %. No structural
  filter by distance to the primary helps.
- "One 94 code per association" as post-processing (drop 94.x secondaries
  when the primary is 94.x; no dev gold site has two 94 codes): F1 +0.1
  (v3), +0.6 (n94), +1.5 (n94b), +1.0 (n94b_zw), +0.3 (n94_secq_m); recall
  never drops. The note sentence alone does not stop lite (firma-0152,
  firma-0564, firma-0416 keep 2–3 codes from 94).
- Confidence floors: `hoch` gives V3 +6.0 but every notes variant −0.6 to
  −1.9; `>=mittel` +1.2 to +4.9. Unstable, as on test in r1.

Spent: $0.854 of $2 (ledger, agent r2-E). Four variants used (the cap).
