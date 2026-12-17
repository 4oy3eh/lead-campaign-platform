# lr2 / R notes: main code on top of Q (2.5-flash-lite)

Base `lr1_Q_k1m` (prompt `rounds/lr1/Q/q_k1.txt`, r_snip10 top 10, runner
`rounds/lr1/Q/run_q.py --sec-floor mittel`). Budget $3 (agent `lr2-R`), dev only.
An earlier attempt stopped before any paid run; it left `err.py`.

## 0. Free analysis (no spend)

Tools here: `err.py golden|multi [VARIANT]` (main-code errors with k1p and
ret25 side by side, gold rank, Q's `wer` sentence; saved as
`err_k1m_{golden,multi}.txt`), `clusters.py` (router conditions on the
candidate list, right counts of existing lite variants inside each set).

Base on dev: golden L1 90.6 / L5 76.4 % (48 errors of 203), multi main L5
72.8 % (28 errors of 103), F1 44 %.

Router sets (r_snip10 top 10), right main codes:

    golden   n   k1m  k1p  k2  v3(ret25)  P_sec
    55>=2   27   20   20   20   22         22     (two or more 55.x candidates)
    01+47   12    7    8    7    7          9
    47+C    66   54   53   54   51         48
    93+94    7    3    3    3    3          3
    94any   55   38   39   38   32         38
    multi 94any 25: k1m 18, v3 11, P_sec 15

The golden k1m errors, by kind:
- **55.x subclass (7 golden + 1 multi):** Q's prompt says "Hotel" and lite
  takes 55.10.1 for a Hotel garni (firma-0110, firma-0048), a
  Gasthof (firma-0574), a Pension (firma-0381); Pension vs Ferienwohnung both
  ways (firma-0175, firma-0195, firma-0035). V3 had 4 of these
  right: this is Q's largest loss against V3.
- **94 / 93 subclass (gold offered):** Dachverband of music clubs -> 94.11
  (gold 94.99.2), Landkreistag -> 94.11 (94.99.9), Seniorenverband ->
  94.20 (94.99.9), Bergsport-Fachverband -> 94.11 (93.19), Kreissportbund
  -> 93.12 (93.19); multi: Bibliotheksverband -> 91.11 (94.11),
  firma-0152 -> 94.99.9 (94.11), KAD -> 94.99.4 (94.99.9).
  Q's Merksatz has "Sportverein -> 93.12.0" and no line for sport
  federations or the 94.99 subclasses.
- **Service Vereine:** TheaterGemeinde (ticket service, gold 82.40.1) ->
  94.99.2; firma-0439 / Niere (gold 88.99.3) -> 94.99.9 (but firma-0220,
  gold 94.99.9, -> 88.99.9: the welfare cases point both ways).
- **Farm / Weingut:** firma-0022 with Hofladen -> 47.21 (01.13.1);
  Weingut -> 11.02 (gold 01.21; V3 right on both).
- **Shop vs maker (47+C):** k1m is already +3 over V3 in this set; the
  remaining errors are single cases (artist potter, firma-0291,
  caterer butcher), no common pattern. Not attacked.
- 11 golden errors have the gold code not offered (not fixable here).

## Plan (5 variants max)

Hypothesis: lite fails the *subclass* inside a well-chosen domain (55.x,
94.x/93.1x) because Q's short Merksätze cover only the coarse choice. A
short decision list for exactly that family, shown **only to documents
whose candidates contain the family** (router; the rest keep q_k1's prompt
and so identical answers at temperature 0), should fix those without
touching the rest.

Runner `run_r.py` (own, copies run_q's schema/floor; one call per document):
- `--blocks FILE`: JSON {block name: {route condition, text}}; matching
  blocks are inserted after Q's Merksätze.
- `--section`: P's `abschnitt` field (enum of the candidates' sections) +
  `[Abschnitt X]` tags, optionally routed.
- `--prefill BASE`: documents the router does not touch get BASE's stored
  answer (identical prompt -> identical answer); only routed documents are
  paid. Rows are marked `prefilled_from`. Checked by a determinism test (E0).

Experiments:
- E0 determinism: q_k1 rerun on 20 golden docs, compare to k1m.
- E1 `lr2_R_blk`: blocks T (94/93.19 candidates), H (>=2 55.x), F (01 in
  top 3 + 47/10/11).
- E2 `lr2_R_blkp`: the same blocks paraphrased (robustness, as required).
- E3 `lr2_R_sec`: q_k1 + abschnitt field + tags everywhere; routes
  simulated for free.
- E4/E5: depending on results.

## Experiment log

### E0 determinism check (`lr2_R_det`, q_k1 + Q schema + floor, 20 golden docs), $0.011
20 / 20 identical code lists to `lr1_Q_k1m`. Lite at temperature 0 is
deterministic here, so `--prefill` (copy k1m's answer for documents no route
touches) is exact. Every later variant pays only for routed documents.

### E1 `lr2_R_blk`: routed text blocks (`blocks_v1.json`), $0.073
Routed: golden 86 / 203, multi 33 / 103 (T 52+, H 25+, F 6+, overlaps).

    variant      golden  vs ref | found prec F1 main codes | base $
    lr1_Q_k1m     76.4%         |  47%  41% 44%  73% 1.99  | 539
    lr2_R_blk     77.8%  +4/-1  |  47%  41% 44%  76% 2.00  | 549
    levels   golden L1-L5 91.1 89.2 83.3 81.8 77.8 | multi main L1-L5 90.3 86.4 82.5 79.6 75.7
    (k1m:          90.6 88.7 81.8 79.8 76.4 |                 90.3 85.4 80.6 77.7 72.8)

- Very few routed documents move at all (golden 6 of 86): an inserted
  block does not reshuffle lite like a whole-prompt edit.
- Fixed: both sport federations (93.19), firma-0022 (01.13.1),
  firma-0035 (55.20.2); multi: firma-0152 (94.11),
  firma-0381 (55.10.4), firma-0329 (47.82). Lost: firma-0119 (94.99.9 ->
  94.99.1).
- **Lite mostly ignores the text:** firma-0048 quotes "Hotel ohne
  Gastronomie" and still answers 55.10.1; Landkreistag, Seniorenverband,
  Musik-Dachverband unchanged although the block names them.

### E2 `lr2_R_fld`: E1 + routed enum fields before the code (`fields_v1.json`), $0.073
`organisation` (T route: kinds of organisation, each labelled with its code;
only options whose code is a candidate, plus "kein Verband"), `unterkunft`
(H route: kinds of accommodation with code). Generated after `wer`, before
`primary_code`.

    lr2_R_fld     79.3%  +8/-2 (p=0.11) | 46% 39% 42% 73% 2.04 | 556
    levels   golden L1-L5 91.1 88.7 83.3 81.8 79.3 | multi main 89.3 85.4 78.6 75.7 72.8

- Per block (golden): H 5 moved +3/-0 (firma-0175, firma-0574, firma-0048);
  T 6 moved +4/-2 (firma-0471, firma-0324, firma-0363, firma-0478; lost
  firma-0433 88.99.9 -> 94.99.9, firma-0427.example 60.31 -> 58.19); F +1.
  Multi: firma-0381 +, firma-0416 94.20 -> 94.12 -, two wrong->wrong.
- Golden L5 +2.9 points: just under the +3 bar. F1 -1.7 (5 more false
  secondaries on T documents: 94.11 under a union, 88.99.9 under firma-0293...).
- The field is almost always consistent with the code (the code follows the
  field). Where it is wrong, the field is wrong: Musik-Dachverband ->
  "Vereinigung von Unternehmen ... Einrichtungen".
- Free post-processing `fieldpost.py` ("the field's code wins inside its
  family": organisation 94.x/93.1x, unterkunft 55.x): +1 (firma-0347 ->
  94.99.9), no loss: golden L5 79.8 % (+9/-2, p=0.07).

### E3 `lr2_R_fldp`: paraphrase of E2 (`blocks_v1p.json`, `fields_v1p.json`), $0.075
Same content, every block and option reworded, options reordered, field
names changed (`art_der_organisation`, `art_der_unterkunft`).

    lr2_R_fldp    79.8%  +8/-1* (p=0.04) | 44% 39% 41% 75% 1.97 | 556
    levels   golden L1-L5 91.1 89.2 83.7 82.3 79.8 | multi main 88.3 84.5 79.6 76.7 74.8

- **The golden gain replicates:** E2 +2.9 points (+8/-2), E3 +3.4 (+8/-1).
  Shared wins: firma-0574, firma-0048, firma-0324,
  firma-0022, firma-0363, firma-0478 (6 of 8). E3 also fixes the
  Musik-Dachverband (94.99.2) and firma-0035; loses firma-0432
  (94.99.9 -> 88.99.9). Multi main L5 +2 (firma-0152, firma-0381).
- **F1 falls on both paraphrases:** 44.0 -> 42.3 / 41.2. Shared: firma-0323
  85.59.2 -> 85.40.3, firma-0329 loses a right secondary when its
  primary moves; few extra false codes on 94 sites (firma-0293 88.99.9, awo).
  About 3 right secondaries of 42 lost, on 26 routed multi documents.
- `fieldpost.py` on E3: -1 net (firma-0392 had the right code with a
  wrong field). **Dropped:** not robust.

### E4 `lr2_R_sec`: q_k1 + P's `abschnitt` field + `[Abschnitt X]` tags on every document, $0.183

    lr2_R_sec     71.9%  +5/-14 | 41% 39% 40% 67% 2.11 | 561
    levels   golden L1-L5 87.2 85.7 79.8 76.4 71.9 | multi main 83.5 79.6 73.8 70.9 67.0

Routed (free, `sim.py`, exact by E0):

    route S94 (a 94 candidate)  golden L5 73.9 (+0/-5) | multi main L5 69.9 | F1 43.2
    route H                      golden L5 75.9 (+1/-2)
    everywhere                   golden L5 71.9 (+5/-14) | multi main L5 67.0 | F1 40.4

- **The section field hurts on top of Q,** at every level and also routed to
  94 documents: the `wer` sentence already does the domain step, and the
  coarse section choice pulls associations to their topic (firma-0242 -> 71.12,
  firma-0202 -> 71.11, firma-0504/firma-0172 -> 72/86) and trades to C
  (Zimmerei -> 16.23, Metallbau -> 28.21). P's gain on V3 does not carry
  over to Q. **Closed.**
- Contrast with E2/E3: a field whose options are the *subclass decision with
  its code* works; a coarse section field does not.

Next, E5 `lr2_R_fo`: ablation, the fields of E2 without the T / H text
blocks (F block kept): are the blocks needed at all?

### E5 `lr2_R_fo`: ablation, E2's fields without the T / H text blocks (F block kept), $0.071

    lr2_R_fo      76.8%  +7/-6 | 45% 40% 42% 74% 2.01 | 544
    levels   golden L1-L5 90.1 87.7 81.8 79.3 76.8 | multi main 90.3 86.4 79.6 76.7 73.8

- Without the text, the T field is unstable: T documents moved 11, +4/-5
  (lost firma-0513 -> 69.20.2, firma-0036 -> 94.12, FDP-OV ->
  94.99.9). H +2/-1. **The block and the field are needed together:** the
  block explains the options, the field makes lite commit to one before the
  code.

### Per route (free, `sim.py` on E2 / E3)

    route H only   golden L5 77.8 (+3/-0) both paraphrases | multi main L5 73.8 | F1 43.7
    route T only   golden L5 77.3 (+4/-2) / 77.8 (+4/-1)   | multi main 71.8 / 73.8 | F1 42.6 / 41.4
    route F only   golden L5 76.8 (+1/-0)                   | F1 44.0

The F1 cost comes from the T route.

## Summary (spent $0.486 of $3; 5 variants + a 20-document determinism check)

- Recommended for test: `lr2_R_fld` and its paraphrase `lr2_R_fldp` (both;
  lite needs the pair). Dev golden L5 +2.9 / +3.4 points (+8/-2, +8/-1),
  multi main L5 +0 / +2, F1 -1.7 / -2.8. Base $556 vs $539.
- Closed: P's abschnitt field on Q (-4.5 everywhere, -2.5 routed to 94).
- Test run: only routed documents need a call if `lr1_Q_k1m`'s test answers
  are prefilled (`--prefill`); the orchestrator needs a copy of run_r.py
  (run_r.py now accepts split test; lab.run lets only the orchestrator use it).
