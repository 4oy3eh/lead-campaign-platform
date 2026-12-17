# r3 / F notes: fix the notes (3.1)

Budget $3 (agent `r3-F`). Base `o_snippool_notes` (pool 1 = snippet top 10,
pool 2 = area codes, A's rules + C's notes). Compare against
`o_snippool_notes` (+ `_rep`) and `r1_C_notes` (+ `_rep`). Dev only.
Runner: `rounds/r1/C/run_c.py` called unchanged with
`--notes research/wz2025/rounds/r3/F/notes_f.json`.

## Analysis (before any paid run)

Dev references:

    variant               golden  found prec  F1  main codes
    o_snippool_notes      82.8 %  64%   62%   63% 80%  1.86
    o_snippool_notes_rep  82.8 %  64%   60%   62% 80%  1.89   (+3/-3 golden vs run 1)
    r1_C_notes / _rep     83.3 %  61/60 59/57 60/58 80%

### Step 2 of the brief, simulated for free (`sim94.py`): drop secondary 94 when primary is 94

    o_snippool_notes      raw F1 63.3 -> post 63.1  (drops firma-0416 94.20.0, a RIGHT code)
    o_snippool_notes_rep  raw F1 62.2 -> post 62.0  (same)
    r1_C_notes / _rep     no site changes
    r2_D_trim             56.5 -> 56.8 (firma-0416 94.12.0 FP dropped); _rep no change

It does not help on dev for either reference -> not run. The judge already
follows "Ein Verband bekommt nur einen Code aus 94"; the only double-94 site
is firma-0416, where the second code is the right one (main code wrong).

### Documents the note fixes target (golden dev, primary; snippool run1/run2)

- firma-0036 94.11 -> 94.12 both runs ("vertritt als
  Berufsverband ... 117 Bildungsträger"): 94.12 persons-only note.
- firma-0498 94.11 -> 94.12 both (members are monitoring organisations).
- firma-0478 94.99.9 -> 94.20 both: risk with E's "Beamtenbünde";
  the 94.20 note says seniors' associations are 94.99.9.
- firma-0211 94.12 -> 94.99.1, firma-0410 94.99.1 -> 94.12 (both runs): science
  societies, catalog-ambiguous; not targeted.
- firma-0266 94.11 -> 08.99 / KEINER: "nicht mit dem Code der Branche seiner
  Mitglieder" (E).
- firma-0147 56.11.4 -> 10.71 both, firma-0091 01.45 -> 10.51 both: C's
  maker sentence in the 47 note (dropped now).
- firma-0301 47.81.1 -> 46.71.1 (run 1): "Verkauf an Privatkunden ... ist 47".
- firma-0408 47.78.9 -> 47.69.9 both, firma-0150 46.21 -> 47.30.2 (run 1).
- firma-0433 88.99.9 and firma-0432 94.99.9 are right in both snippool
  runs; must stay right under the narrowed Wohlfahrt clause.
- multi main: firma-0575 94.11 -> 94.12 (persons note), firma-0416
  94.20 -> 94.12 (94.20 "Beamtenbünde", "Gewerkschaft" in META),
  firma-0220 94.99.9 -> 88.99.9 (Landesverband: narrowed clause names
  Landes-/Dachverbände), firma-0118 47.69.9 -> 90.11.4
  (Direktvertrieb is retail), firma-0563.example 86.92 -> 88.99.9 (Kreisverband with
  own services; candidate 86.92 is #10).
- Not fixable by notes: firma-0154 (94.12 only in pool 2),
  firma-0245, firma-0504, firma-0090, firma-0577 (right code not offered).

### Step 3 (bullet on goods sold with the own service)

firma-0387 ("Sie können diese Produkte auch bei uns im Salon
kaufen"): 47.75.0 found by every run without A's bullet (pool base, snip10,
V4) and by none with it. Other dev sites with a 47.x secondary at a service
primary: firma-0185 (right, kept by all), firma-0188 47.78.1 (FP in
all runs already), firma-0573 47.69.9 (FP in 3 runs), firma-0073
47.27 (FP once). Risk looks small on dev; check the flips.

## Files

- `notes_f.json` (30 keys) = C's `notes.json` with:
  - `46`: "Verkauf an Privatkunden, auch Direktvertrieb, ist Einzelhandel (47)";
  - `47`: "Einzelhandel = Verkauf an Privatkunden, auch Direktvertrieb" +
    Hauptsortiment sentence; the maker sentence dropped;
  - `94.11.0`: E's version (+ "not the members' trade code", 94.20) plus
    "auch Verbände von Schulen, Bibliotheken oder Kliniken";
  - `94.12.0`: members are individual persons; associations of companies,
    Träger or institutions (schools, libraries, clinics) are 94.11 "auch wenn
    sie sich Berufsverband nennen"; + E's "not the members' profession code";
  - `94.20.0`: E's (Beamtenbünde) + "Seniorenverband ehemaliger Beschäftigter
    ist 94.99.9";
  - `94.99`: E's catalog corrections (94.99.3 / 94.99.4 / 9 list, Sport ->
    93.19.0) with the Wohlfahrt clause narrowed: Landes-/Dachverbände whose
    members are independent Träger -> 94.99.9; a welfare association running
    its own care, Kitas, advice or ambulance service is coded by those;
  - `93.19.0`: D's sports-federation note.
- `r3_F_notes.txt` = `r1_C_notes.txt` (copy, unchanged).
- `r3_F_shop.txt` = the same with A's bullet softened: material used in the
  own service is not coded; goods the site explicitly offers for sale on
  their own (shop, products in the salon to buy) are retail.
- `sim94.py`: the free post-processing simulation.

## Plan (at most 3 variants; best one twice)

1. `r3_F_notes` golden + multi dev (~$0.53 list).
2. `r3_F_shop` multi dev (~$0.19); golden only if multi does not lose.
3. One variant left for a fix after reading the flips (drop a note that
   breaks more than it fixes), else unused.
4. Repeat of the best (`_rep`), golden + multi (~$0.53).
Expected ~$1.6-2.2; stop at $3.

Commands (repository root):

    python research/wz2025/rounds/r1/C/run_c.py research/wz2025/rounds/r3/F/<spec>.json <dataset> dev --agent r3-F --notes research/wz2025/rounds/r3/F/notes_f.json --workers 3
    python research/wz2025/harness/board.py --split dev --ref o_snippool_notes
    python research/wz2025/rounds/r2/D/gdiff.py o_snippool_notes o_snippool_notes_rep r3_F_notes ...

## Log

### Run 1: `r3_F_notes` golden + multi dev (paid $0.354 + $0.185)

    variant               golden  vs o_snip  vs r1_C | found prec  F1  xdiv main codes  right/false sec  base $
    o_snippool_notes      82.8 %             +7/-8   |  64%  62%  63%  55%  80%  1.86   56 / 34          1,642 + 222
    o_snippool_notes_rep  82.8 %  +3/-3      +9/-10  |  64%  60%  62%  55%  80%  1.89   56 / 37          1,643 + 222
    r3_F_notes            82.8 %  +3/-3 (both)  +7/-8 |  62%  61%  61%  52%  82%  1.85   54 / 35          1,658 + 222

Golden flips (gdiff, vs both snippool runs):
- fixed: firma-0036 94.12 -> 94.11 (persons note), firma-0478
  94.20 -> 94.99.9 (94.20 seniors sentence), firma-0408 47.69.9 -> 47.78.9.
- lost: firma-0576 10.13.9 -> 10.11.9 (also lost in both D-trim runs:
  the maker sentence held it; borderline doc, "Schlachtbetrieb ... mit
  Hofladen"), firma-0392 94.99.2 -> 94.11 (also wrong in
  o_snippool_rep: a Dachverband of music clubs read as "members are
  organisations"), firma-0427.example (noise; flips in every run).
- unchanged wrong: firma-0147 10.71 and firma-0091 10.51 (wrong in all
  snippool runs with or without the maker sentence: not the note), firma-0498
  (94.11 not offered in pool 1), firma-0266 (94.11 not offered; now KEINER),
  firma-0211 (94.12 not offered), firma-0410 94.12 -> 94.11 (still wrong).
- firma-0433 88.99.9 and firma-0432 94.99.9 stay right (narrowed
  Wohlfahrt clause is safe).

Multi flips (`mdiff.py`):
- fixed: firma-0416 main 94.12 -> 94.20 (and no double-94), firma-0220 main
  88.99.9 -> 94.99.9 (narrowed Wohlfahrt clause), firma-0575 94.11 (as
  in snippool rep), firma-0445 main 77.22, firma-0378 main 26.30 (noise), firma-0564.
- lost: firma-0329 47.82.0 (also lost in rep), firma-0287 31.00.6,
  firma-0552 main 96.22 -> 96.21, firma-0526 main, firma-0251 58.13,
  firma-0165 +47.75.0 FP (noise-type flips, none on a changed note's code
  except firma-0165's 47 note).
- firma-0118 still 90.11.4: the Direktvertrieb hint did not move it.

Reading: the 94 fixes work exactly where targeted (5 association docs fixed,
1 lost); the main code on multi rises 80 -> 82 %. F1 61 vs 63 / 62 is inside
the reference's own spread (2 sec codes fewer right). Golden equal.

### Run 2: `r3_F_shop` multi dev (paid $0.186)

    variant      found prec  F1  xdiv main codes  right/false sec  base $
    r3_F_notes    62%  61%  61%  52%  82%  1.85   54 / 35          1,658 + 222
    r3_F_shop     66%  62%  64%  60%  79%  1.88   57 / 35          1,653 + 222

Bullet flips (shop vs notes, same notes file):
- fixed: firma-0387 +47.75.0 (the target); firma-0165's 47.75.0
  FP gone.
- no new retail secondary at a service primary anywhere (checked: firma-0188,
  firma-0573, firma-0073, firma-0552, firma-0185 unchanged).
- the other flips are the usual run noise in both directions (firma-0578
  66.x financing back, firma-0037 / metallbau main lost; firma-0040 25.51,
  firma-0593 85.59.9, firma-0563 53.20.4, firma-0251 58.13 found; firma-0220 main back to
  88.99.9: the narrowed Wohlfahrt clause holds 1 of 2 runs).
- Golden not run for shop alone: the bullet is about secondaries; golden
  is measured on the final variant (twice).

### Variant 3 `r3_F_final` = shop bullet + `notes_f2.json`

`notes_f2.json` = notes_f.json plus one fix for the one note-caused loss
that repeats (firma-0392 94.99.2 -> 94.11 in 2 of 3 snippool runs,
"Dachverband" of Chor- und Instrumentalverbände read as "members are
organisations"):
- 94.11.0 "Nicht: ... Dachverbände von Musik-, Kultur- oder Sportvereinen
  (94.99.2, 93.19.0)";
- 94.99 "Ein Dachverband von Musik-, Chor-, Kultur- oder Heimatvereinen ist
  94.99.2."
Not restored: the maker sentence (firma-0576 is borderline and the
brief asks to drop it; firma-0147 / firma-0091 are wrong on snippool
either way).
Plan: final golden + multi, then final_rep golden + multi.

### Run 3 + 4: `r3_F_final` and `r3_F_final_rep`, golden + multi (paid $0.357 + 0.123, $0.205 + 0.129)

    variant           golden  vs o_snip  vs r1_C  | found prec  F1  xdiv main codes right/false sec  base $
    r3_F_final        81.8 %  +4/-6      +8/-11   |  64%  62%  63%  59%  80%  1.90  58 / 36          1,671 + 222
    r3_F_final_rep    81.8 %  +4/-6      +7/-10   |  64%  58%  61%  59%  81%  1.96  58 / 42          1,670 + 222

Golden flips, consistent in both final runs:
- fixed (as in r3_F_notes): firma-0036, firma-0478, firma-0408;
  firma-0392 94.99.2 right in both (the club-umbrella sentence's
  target; it was right in 2 of 4 earlier snippool-type runs, so weak evidence).
- lost in both, never lost before: firma-0080 (hoteliers' association) 94.11 ->
  94.12, firma-0432 94.99.9 -> 94.11, firma-0164 96.99.3 -> 85.51.
  The first two are 94 notes: notes_f2's longer 94.11 "Nicht" list and the
  extra umbrella sentence in 94.99 break more than they fix -> notes_f2 out.

Multi, the softened bullet (3 runs with it: shop, final, final_rep; 4 without):
- firma-0387 47.75.0 found in 2 of 3 runs with it, 0 of 4 without.
- but firma-0578' financing / insurance 66.19.2 + 66.22.2 come back in
  3 of 3 runs with it, 0 of 4 without (A's "Zusatzleistungen zum eigenen
  Verkauf" weakened); firma-0440 74.12.0 also 3 of 3 vs 0 of 4.
- So +1 right for +3 false: it does cost elsewhere -> bullet out (brief:
  only if it costs nothing).
- firma-0220 main 94.99.9 only in r3_F_notes (1 of 4 runs with the narrowed
  clause): the narrowing is safe (firma-0433 right everywhere) but weak.
- firma-0020 back to insurer codes in both final runs (main lost in final_rep).

Decision: the best variant is `r3_F_notes` (notes_f.json, prompt unchanged).
Variant budget used (3); run `r3_F_notes_rep` as its second run.

### Run 5: `r3_F_notes_rep` golden + multi (paid $0.354 + $0.185)

    variant           golden  vs o_snip  vs r1_C  | found prec  F1  xdiv main codes right/false sec
    r3_F_notes        82.8 %  +3/-3      +7/-8    |  62%  61%  61%  52%  82%  1.85  54 / 35
    r3_F_notes_rep    81.8 %  +4/-6      +8/-11   |  62%  57%  59%  52%  83%  1.89  53 / 40
    o_snippool_notes  82.8 / 82.8 %               |  64%  62/60 63/62 55% 80%  1.86-1.89 56 / 34-37

Per-note tally over the 6 F runs (4 with notes_f, 2 with notes_f2) against
the 2 reference runs:
- 94.12 persons only: firma-0036 fixed 6/6 (ref 0/2);
  firma-0575 (multi main) right 6/6 (ref 1/2). Breaks: firma-0432
  94.99.9 -> 94.11 in 3/6 (ref 0/2): most likely the word "Träger" in the
  94.12 note's "Nicht: Verbände, deren Mitglieder Unternehmen, Träger oder
  Einrichtungen sind (94.11.0)" (DWBO "vertritt rund 400 selbstständige
  Träger"). Keep the note without "Träger".
- 94.20 (Beamtenbünde + seniors sentence): firma-0478 fixed 6/6
  (ref 0/2); firma-0416 main 94.20 6/6 (ref 0/2; ref had it only as a
  secondary). Keep.
- Wohlfahrt narrowed: firma-0220 main fixed 1/6; firma-0433 right 6/6.
  Safe but weak. Keep.
- 46/47 Direktvertrieb, maker sentence dropped: firma-0408 fixed 6/6;
  firma-0118 1/6 (not the lever); firma-0301 unchanged (1/2 vs 1/2);
  firma-0576 lost 2/4 notes_f runs (ref 0/2; borderline doc).
  About even.
- notes_f2 club umbrella: firma-0392 right 2/2 (notes_f 0/2, ref
  1/2); firma-0080 lost 2/2 (0/6 elsewhere). Even -> drop.
- Softened goods bullet: firma-0387 +47.75.0 2/3; firma-0578 66.19.2 + 66.22.2
  and firma-0440 74.12.0 back 3/3. Drop.
- Post-processing (one 94 code): simulated, no gain. Drop.

Bottom line on dev: r3_F_notes golden 82.8 / 81.8 (ref 82.8 / 82.8: -0.5 on
average, within 1 point), F1 61 / 59 (ref 63 / 62), multi main 82 / 83 %
(ref 80 / 80). One of the 2.5 F1 points is firma-0416: the reference counted
94.20 as a right secondary under a wrong main code. No variant beats the
reference beyond noise.

Total r3-F spend: $2.08 of $3 (ledger lines of agent r3-F).
