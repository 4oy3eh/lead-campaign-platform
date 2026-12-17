# r2 / D notes: combine and cut cost (3.1)

Budget $5 (agent `r2-D`). Reference `r1_C_notes` (+ `_rep`), dev only.
Runner for everything: `rounds/r1/C/run_c.py` (called, not edited) with
`--notes research/wz2025/rounds/r2/D/notes_trim.json`; `--single` for the r_snip10
variants.

## Analysis (before any paid run)

- r1 winner = pool base + A's rules (`r1_A_pool2.txt`) + C's notes. Dev
  r1_C_notes: golden 83.3 %, F1 60 / 58 %, base $1,653 + 222.
- C's own over-fire list (C NOTES, golden side effects): generic `46` /
  `47` prefix notes (8 shop docs lost on 2.5-lite; firma-0147 56.11.4 -> 10.71
  and firma-0091 01.45 -> 10.51 on 3.1 through the maker sentence),
  the Wohlfahrt clause (firma-0433 88.99.9 -> 94.99.9),
  firma-0471 93.19.0 -> 94.11 (the 94.11 note grabs sports
  associations; golden has 3 sports federations at 93.19.0: firma-0197,
  firma-0324, firma-0471).
- ret31_snip10 false secondaries on dev are mostly pool-1 neighbours that
  the notes target (firma-0029 43.91, firma-0595 95.24, zimmerei 16.23 /
  16.27). So notes + A's bullets should carry over; the pool-2 three-question
  paragraph needs a single-list form.

## Files

- `notes_trim.json` (28 keys): C's notes minus `46`, `47` (removes the
  maker sentence too); 94.11.0 and 94.99 without the Wohlfahrt / umbrella
  clause and with "Sportverbände: 93.19.0"; new `93.19.0` note (sports
  federations, leagues, Landes-/Fachverbände of a sport; a single club is
  93.12.0).
- `r2_D_trim.txt` = `r1_C_notes.txt` unchanged (copy).
- `r2_D_cap4.txt` = the same with "bis zu **vier** Sekundärcodes"; spec
  `max_secondary` 4.
- `r2_D_snip.txt` = r1_C_notes.txt with the pool-2 paragraph turned into
  "Prüfe jeden Sekundärcode ... alle drei Antworten Ja" (the test on every
  secondary, without "die meisten davon treffen nicht zu").
- `r2_D_snipb.txt` = r1_C_notes.txt with the pool-2 paragraph removed
  (bullets + notes only).

## Plan (4 variants + reps)

1. `r2_D_trim` (pool, golden + multi) ~$0.54. Then `_rep`.
2. `r2_D_cap4` (pool, multi first ~$0.19; golden if it is promising).
3. `r2_D_snip` and `r2_D_snipb` (single list r_snip10 top 10): multi first
   (~$0.15 each), the better one on golden (~$0.28), then `_rep` on both.
4. Best 3.1 variant gets a second run (`_rep`).
Expected total ~$3; stop at $5.

Commands (from the repository root):

    python research/wz2025/rounds/r1/C/run_c.py research/wz2025/rounds/r2/D/<spec>.json <dataset> dev --agent r2-D --notes research/wz2025/rounds/r2/D/notes_trim.json [--single] --workers 3
    python research/wz2025/harness/board.py --split dev --ref r1_C_notes

## Log

### Batch 1: four variants on multi dev (paid $0.183 + 0.166 + 0.163 + 0.184)

    variant      found prec  F1  xdiv main codes  base $      TP FP miss main_ok
    r1_C_notes    61%  59%  60%  53%  80%  1.86   1653+222    54 37 34 82
    r1_C_notes_rep60%  57%  58%  51%  80%  1.90   1643+222    54 41 35 82
    r2_D_trim     59%  54%  56%  49%  79%  1.84   1626+222    49 41 36 81
    r2_D_cap4     60%  47%  53%  53%  80%  2.01   1632+222    50 56 35 82
    ret31_snip10  52%  44%  48%  43%  76%  2.11   1320        51 64 42 78
    r2_D_snip     51%  53%  52%  41%  80%  1.79   1472        44 39 43 82
    r2_D_snipb    53%  51%  52%  43%  79%  1.95   1445        50 49 41 81

- cap4: +15 false codes, +1 right one. The judge fills the fourth slot
  (firma-0578 66.19.2 / 66.22.2 back, firma-0466 82.30, firma-0440 74.12,
  firma-0010 31.00.3 / 31.00.6). Dropped: no golden, no rep.
- trim vs C_notes: within the two C runs' spread on FPs (41 vs 37 / 41),
  5 fewer TP (Pferdehof 01.62, firma-0329 47.82, firma-0308 43.33,
  makeup / firma-0287 differ between C's own runs). firma-0118
  answered KEINER (C: 47.69.9 / 46.18.8): the 46 note was the only hint
  that direct sales to private people is retail.
- Single list: the notes + bullets cut ret31_snip10's false codes 64 -> 39
  (snip) / 49 (snipb), F1 48 -> 52 both. Fixed vs snip10: firma-0029
  43.91 / 43.99, Apotheke 47.74.2, firma-0020 65.x, metallbau 25.11, firma-0067
  43.12, firma-0466 56.30.3, firma-0247; main fixed: firma-0191 and
  firma-0308 47.53, firma-0336 85.10.2, firma-0445 77.22, firma-0416 94.20.
  The three-question test (snip) costs 6 right codes for 10 false: at
  F1's break-even, as A found for pool 1.

### Batch 2: golden dev (paid $0.350 + 0.315 + 0.308)

    variant       golden  vs r1_C_notes  vs ret31_snip10
    r1_C_notes    83.3 %
    r2_D_trim     83.3 %  +7/-7          +12/-7
    ret31_snip10  80.8 %  +10/-15
    r2_D_snip     81.8 %  +9/-12         +6/-4
    r2_D_snipb    80.8 %  +8/-13         +5/-5

`gdiff.py` (free): the trim did what C predicted on 3.1:
- fixed: firma-0433 88.99.9 (Wohlfahrt clause gone), firma-0147 56.11.4
  (maker sentence gone), firma-0408, firma-0150, firma-0610, firma-0014;
- lost: firma-0432 94.99.9 -> 94.11 (the same clause was what fixed
  it), firma-0301 47.81.1 (46 note), firma-0091 still 10.51 in both,
  firma-0277, firma-0507, firma-0297, firma-0046 (noise: both directions in r1).
Single list: the notes keep the 94 fixes where the right code is offered
(firma-0080, firma-0392, firma-0518) but firma-0036,
firma-0211, firma-0478, firma-0327 stay wrong on r_snip10 in all three
single-list runs and right on the pool base: candidate lists differ.

### Batch 3: second runs (paid trim_rep $0.148 + 0.215, snip_rep $0.137 + 0.213, snipb_rep $0.112 + 0.214)

    variant         golden  vs C_notes vs snip10 | found prec F1  xdiv main codes  TP FP miss
    r2_D_trim_rep   82.3 %  +6/-8      +10/-7    |  62%  58%  60%  54%  79%  1.86  52 38 33
    r2_D_snip_rep   81.3 %  +8/-12     +6/-5     |  51%  50%  50%  41%  80%  1.82  43 43 43
    r2_D_snipb_rep  81.8 %  +10/-13    +6/-4     |  53%  50%  51%  43%  78%  1.92  48 48 41

- trim, two runs: F1 56 / 60 (mean 58) vs r1_C_notes 60 / 58 (mean 59);
  golden 83.3 / 82.3 vs 83.3. Neutral. Stable golden swaps in both runs:
  gained firma-0408, firma-0150, firma-0433, firma-0014, firma-0394,
  firma-0147; lost firma-0432, firma-0576 (10.13.9 -> 10.11.9),
  firma-0277, firma-0507, firma-0046, firma-0297.

### Batch 4: second run of the reference ret31_snip10 (paid $0.149 + 0.282)

`r2_D_snip10ref_rep.json` = ret31_snip10 spec renamed, `harness/run.py`.

    r2_D_snip10ref_rep  80.8 % (+1/-1 vs ret31_snip10) | found 52% prec 44% F1 47% xdiv 41% main 79% codes 2.08

The single-list reference is very stable (golden +1/-1, F1 48 / 47). So
the single-list gain is real on dev: F1 47.5 -> 51 (snip) / 51.5 (snipb),
precision 44 -> 50-53 %, golden 80.8 -> 81.3-81.8 %, main 76-79 -> 78-82 %.
Still ~7 F1 points under the pool recipe (found 51-53 vs 59-62: the side
activities are not in the single top 10).

Single-list cases (4 rule runs vs 2 reference runs):
- fixed in all 4: firma-0029 43.91.0, Apotheke 47.74.2, firma-0191 main
  47.53.0, firma-0416 main 94.20.0;
- fixed only with the three-question test (snip): firma-0020 65.x insurer codes
  at an insurers' association (bullet alone: no);
- lost in all 4: firma-0387 47.75.0 (true shop of a hair salon);
  firma-0593 85.59.9 lost with the test only; firma-0329 47.82 / 95.31.4 lost
  with the test;
- firma-0575 94.11 -> 94.12 in 3 of 4 (the 94.12 "Fachleute" note).

Total r2-D spend: $3.14 of $5. Stopped: four variants used, the questions
of the brief answered.
