# lr1 / P notes: main code and the hierarchy (2.5-flash-lite)

Reference `ret25_snip10` (V3, areas_first, r_snip10, top_k 10, thinking 0).
Bar: golden L5 +3 points with sign p < 0.2, or multi F1 +4 with golden L5 >= -1.

## 0. Error analysis (free; `confuse.py`, `bysec.py`)

Reference dev: golden L1 87.2 % / L5 74.4 %; multi main L1 80.6 % / L5 64.1 %;
F1 35 %. 3.1 on the same candidates (`ret31_snip10`): golden L1 94.1 %.

**Where lite loses L1** (golden dev 26 docs wrong at L1, multi 20):
- gold candidates offered: golden 19 of 26 wrong-L1 docs had the gold code
  in the top 10, 22 of 26 a code of the gold Abschnitt. So it is a choice
  problem, not retrieval. 3.1 gets L1 right on 16 of the 26.
- **Abschnitt T (94, associations) is most of the gap.**

  | gold section | golden n | lite L1 / L5 | 3.1 L1 / L5 | multi n | lite L1 / L5 | 3.1 L1 / L5 |
  |---|---|---|---|---|---|---|
  | T | 53 | 41 / 36 | 52 / 41 | 29 | 17 / 13 | 23 / 20 |
  | all others | 150 | 136 / 115 | 139 / 123 | 74 | 66 / 53 | 70 / 58 |

  golden: of lite's 14-doc L1 gap to 3.1, 11 are T. Given T right at L1,
  lite is right at L5 on 36 of 41 (88 %): fixing L1 for T carries to L5.
- The T errors are "the members' trade" picked at rank 1: Kork-Verband ->
  16.28 (94.11 at #5), Brauerbund site -> 11.05 (94.11 #6),
  Kreishandwerkerschaft -> 69.20.2 (94.11 #1!), Vereinigung der
  Prüfingenieure -> 71.12.2 (94.12 #3), Verband öffentlicher Versicherer ->
  65.11, Notarkammer -> 69.10.1, Bibliotheksverband -> 91.11, Fachverband
  Nephrologie -> 85.33.1, Jagdverband -> 01.70. Also 94.x not offered on
  ~6 golden + 5 multi (cannot fix by choice).
- **G vs C (shop vs maker):** 5 cases, lite picks the rank-1 manufacturing
  code for a shop (office furniture shop -> 31.00.1, tyre dealer -> 22.11,
  pet shop -> 20.42, Raumausstatter -> 31.00.5). The text names the
  brands sold ("Hersteller: ...").
- Other: R vs T (patient leagues, gold 88.99.3; 3.1 also wrong), Q vs S/T
  (dance/karate school -> 85.51), single cases.
- L2 errors with L1 right are rare (4 golden, 3 multi): the loss is at L1.
- Rank bias: lite picks candidate #1 on 141 of 203 golden docs.

**Hypothesis.** Lite does not decide the domain (what kind of organisation,
which Abschnitt) before it reads the code titles, so the rank-1 title of
the members' trade or of the product wins. A schema field that makes it
commit to the Abschnitt (and/or the kind of organisation) before the code,
with a one-line definition per section and two boundary rules (association
!= members' trade; selling others' goods != making them), should move T and
G docs without touching secondaries.

Plan (<= 5 variants, ~$0.21 each for golden + multi dev):
1. `lr1_P_sec`: Abschnitt field (enum = sections among the candidates,
   descriptive labels) after the areas, before primary_code; short section
   block in the prompt.
2. `lr1_P_grp`: candidates grouped under section headings (no new field).
3. `lr1_P_org`: a field for the kind of organisation before the code.
4. combination / `detailed` on the best.

## Runs

### Run 1: `lr1_P_sec` ($0.215 paid)
`run_p.py --section --tag` (label set 1). V3 + field `abschnitt` after the
areas and before the code (enum = sections among the candidates, my short
labels), `[Abschnitt X]` appended to each candidate title, a short ABSCHNITT
block (association != members' trade; G only for others' goods, C only with
own production; sport club S, school Q).

| variant | golden L1 | L2 | L3 | L4 | L5 | multi L1 | L5 | vs ref | F1 | prec | found | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ret25_snip10 | 87.2 | 85.2 | 79.8 | 76.4 | 74.4 | 80.6 | 64.1 | | 35 | 29 | 45 | 2.67 | 622 |
| lr1_P_sec | 91.1 | 89.2 | 82.3 | 78.8 | 75.9 | 80.6 | 64.1 | +13/-10 | 37 | 30 | 46 | 2.63 | 660 |

- T fixed broadly: golden T L1 41 -> 48/53, multi T 17 -> 20/29 (L5 13 -> 17).
  Kork-Verband, Brauerbund, Jagdverband, VÖV, firma-0323, Stadtentwickler now 94.
- New losses from the C wording: trades went to C (Tischlerei 43.32.2 -> 31.00.6,
  Metallbau 43.42.1 -> 28.21.9), wholesaler/shop -> C (firma-0222, firma-0291),
  advertising agency -> 18.12; multi F L1 8 -> 5.
- The abschnitt field drives the code: inconsistent on 3 of 203 golden, 6 of 107 multi.
- Remaining T misses decide the section from the **areas**, which for an
  association list the members' trade (firma-0242: "Prüfingenieure für Baustatik" -> N;
  Kreishandwerkerschaft: "Buch- und Steuerstelle" -> N). So the
  organisation kind must be fixed before the areas.

### Run 2: `lr1_P_org` ($0.220 paid)
`run_p.py --org --org-first --section --tag --labels 2`. lr1_P_sec + a field
`organisationsart` (5 kinds) generated first, before the areas; label set 2
(C "in eigener Werkstatt oder Fabrik", F "Bauhandwerk ... Montage am
Bauwerk"); block TRÄGER UND ABSCHNITT (association rule, Verein: sport S /
others T, G/C/F one line each).

| variant | golden L1 | L2 | L3 | L4 | L5 | multi L1 | L5 | vs ref | F1 | prec | found | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| lr1_P_org | 88.2 | 86.2 | 79.8 | 76.4 | 72.9 | 84.5 | 66.0 | +9/-12 | 35 | 28 | 47 | 2.61 | 676 |

- multi T L1 23/29 (as 3.1), L5 19; multi L1 +4 docs. But golden L5 -1.5 and
  golden L1 only +2 docs: the org field moves 94 subclasses around
  (Diakonie 94.99.9 -> 94.11, firma-0119 -> 94.99.1, firma-0268 82.40.1 -> 94.99.2).
- The C/F wording did not bring the trades back (Tischlerei, Metallbau still C).
- Even with organisationsart = Verband, the areas list the members' trade
  (firma-0242, Kreishandwerkerschaft) and the code follows the areas: **the areas
  step is where associations go wrong**, so the next try decides the
  Abschnitt before the areas.

### Run 3: `lr1_P_first` ($0.212 paid)
`run_p.py --section --section-first --tag --labels 3`. The abschnitt field
generated first (before the areas); ABSCHNITT block with the association
rule and the sport/school line only (G/C rule dropped); neutral C label.

| variant | golden L1 | L2 | L3 | L4 | L5 | multi L1 | L5 | vs ref | F1 | prec | found | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| lr1_P_first | 87.2 | 85.7 | 79.8 | 76.8 | 73.9 | 80.6 | 62.1 | +9/-10 | 33 | 29 | 39 | 2.51 | 650 |

- Worse than lr1_P_sec everywhere; found drops 46 -> 39 % (the section
  decided before the areas narrows the areas).
- Fixes Kreishandwerkerschaft and firma-0471, loses Diakonie
  (-> 88.99.9), firma-0433 (88.99.9 -> 94.99.9), firma-0409 (-> 84.11).
- Trades still go to C without any G/C rule and with a neutral C label
  (Tischlerei, Zimmerei, Metallbau): **the F -> C shift comes from the
  section decision itself**, not from the rule text.

Paired sign tests per level (`lsign.py`, vs ret25_snip10):
- lr1_P_sec golden: L1 +13/-5 p=0.10, L2 +14/-6 p=0.12, L5 +13/-10 p=0.68; multi +6/-6 .. +7/-7.
- lr1_P_org golden: L1 +9/-7, L5 +9/-12; multi L1 +9/-5 p=0.42.
- lr1_P_first golden: L1 +9/-9, L5 +9/-10.

Tokens: ref 5,234 in / 329 out per golden doc; lr1_P_sec 5,572 / 345 (+6 % cost).

### Run 4: `lr1_P_grp` ($0.216 paid)
`run_p.py --section --group`: lr1_P_sec's prompt and field, the candidates
grouped under Abschnitt headings instead of the `[Abschnitt X]` tags.

| variant | golden L1 | L2 | L3 | L4 | L5 | multi L1 | L5 | vs ref | F1 | prec | found | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| lr1_P_grp | 88.7 | 86.2 | 78.8 | 75.4 | 73.4 | 82.5 | 65.0 | +8/-10 | 36 | 30 | 45 | 2.67 | 660 |

- Grouping is worse than tags on golden (vs sec: L1 +3/-8, L5 +6/-11).

### Free: where the gains sit (documents with a 94.x candidate)
55 of 203 golden dev docs and 25 of 103 multi have a 94.x code in the top 10
(43 / 22 of them have a 94 gold code; 44 / 25 overall). Split:

| variant | golden L5 94-docs (55) | others (148) | multi L5 94-docs (25) | others (78) |
|---|---|---|---|---|
| ret25_snip10 | 32 | 119 | 11 | 55 |
| lr1_P_sec | 38 | 116 | 15 | 51 |
| lr1_P_org | 30 | 118 | 18 | 50 |
| lr1_P_first | 32 | 118 | 14 | 50 |
| lr1_P_grp | 31 | 118 | 14 | 53 |
| ret31_snip10 | 39 | 125 | 19 | 59 |

L1 on the 94-docs: golden ref 41, sec 49, org 43, first 42, grp 46 (3.1: 52);
multi ref 16, sec 20, org 23, first 20, grp 19 (3.1: 22).
- Every domain-first variant raises L1 on the 94-docs; every one loses 1-5
  docs elsewhere (prompt jitter and trades -> C). So: apply the domain step
  **only where an association code is among the candidates**, and give all
  other documents V3 unchanged (identical prompt -> identical answers at
  temperature 0).
- `sim_router.py` (free, exact under determinism): router(sec) golden L5
  77.3 % (+6/-0, p=0.03), multi main L5 68.0 %, F1 36.3 %; router(org) golden
  73.4 %; router(first) 74.4 %; router(grp) 73.9 %.

### Run 5: `lr1_P_r94` ($0.206 paid)
`run_p.py --route 94` with spec template V3 and route template
lr1_P_sec.txt. Real run of the router; reproduces the simulation exactly
(310 of 310 code lists identical to the source runs).

| variant | golden L1 | L2 | L3 | L4 | L5 | multi L1 | L2 | L3 | L4 | L5 | vs ref | F1 | prec | found | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ret25_snip10 | 87.2 | 85.2 | 79.8 | 76.4 | 74.4 | 80.6 | 77.7 | 70.9 | 68.0 | 64.1 | | 35 | 29 | 45 | 2.67 | 622 |
| lr1_P_r94 | 91.1 | 89.2 | 83.3 | 79.8 | 77.3 | 84.5 | 81.6 | 75.7 | 72.8 | 68.0 | +6/-0* | 36 | 31 | 45 | 2.62 | 634 |

Paired per level: golden L1 +9/-1 p=0.02, L5 +6/-0 p=0.03; multi main L1
+5/-1 p=0.22, L5 +6/-2 p=0.29.

**Caveat.** golden L5 +2.96 points: just under the bar's +3. The router's
condition came from the dev error analysis, and its routed prompt (sec) is
the best of four on the golden 94-docs (the other three were at or below the
reference there). L1 on the 94-docs rose in all four, so the L1 gain is the
robust part; the L5 gain may shrink on test.

Total spent lr1-P: ~$1.07 of $3 (5 variants, the limit).
