# r1 / A — rules from errors: notes

Base: `ret31_pool10p3v2` (3.1, pools 10 + 3, prompt V4) and its `_rep`.
Port target: `lite25_v3` (2.5-lite, V3, areas_first).

## 1. Error analysis (dev, before any paid run)

Tool: `research/wz2025/rounds/r1/A/fpstats.py VARIANT...` (free, reads results).

| run | secondaries pool 1 TP / FP | pool 2 TP / FP | misses: not offered / pool2 / pool1 |
|---|---|---|---|
| ret31_pool10p3v2 | 42 / 36 | 15 / 29 | 16 / 5 / 9 |
| ..._rep | 47 / 36 | 15 / 26 | 16 / 6 / 6 |

- 53 of the FPs occur in both runs: the FPs are systematic, not noise.
- Pool 2 secondaries are right only 34 % of the time (pool 1: 54 %).
- Of 30 misses 16 were never offered; several more hit the 3-code cap
  (firma-0503, firma-0440, firma-0010). Little recall left to gain by prompting;
  the lever is cutting FPs without losing the 57-62 TPs.

### FP types (union of both runs, ~74 FPs; counts approximate)

1. **Association / union / chamber / Fachgesellschaft services for members
   (~14, mostly pool 2).** Congress or Tagung -> 82.30.0 (firma-0293, firma-0564,
   firma-0172/dgbmt, firma-0106); member seminars -> 85.59.x / 85.69.0
   (firma-0106, firma-0274 trainer licences, firma-0504 wrong subclass);
   Verbandszeitschrift / Schriftenreihe -> 58.11.0 (firma-0189); energy pool for
   members -> 35.40.0 (firma-0102); members' wood marketing -> 46.13.1
   (firma-0152); insurers' association -> 65.x (firma-0020).
   Must keep: open, fee-charging further training for professionals
   (firma-0577 85.59.2, firma-0323 85.59.2, firma-0593 85.59.9).
2. **Sub-services of one trade / neighbouring code of the main (~22,
   mostly pool 1).** firma-0029 43.91.0 masonry; Tischlerei 43.34.2
   glazing; Zimmerei 16.23.0 + 43.23.0; Dachdecker 43.41.2 + 43.32.2;
   Stahlbau 25.53.0 + 29.20.0; Kfz-Lackierer 25.53.0; CNC firm 62.10.3 +
   74.11.1 (CAM software, design = part of machining); firma-0289 27.32.0;
   Metallbau 33.12.0 + 25.11.0; Werbeagentur 74.12.0 graphic design;
   make-up artist 96.21.0 hairstyling; Steinmetz 91.30.1 restoration;
   Raumausstatter 43.33.0 (firma-0191; but firma-0308 43.33.0 is TP:
   "Parkett schleifen" as own service); firma-0166 71.12.2 / 71.20.0 (checking
   = 71.12.6 already coded; firma-0039 71.12.2 is TP).
   The V4 prompt already names masonry at Hochbau and glazing at a joiner,
   and 3.1 still codes them: restating is not enough, the rule needs a test.
3. **Same activity, other object / customer / size variant (~7).**
   firma-0344 68.32.2 + 68.31.2 beside 68.32.1 + 68.31.1 (Wohn vs Gewerbe);
   firma-0037 68.31.1 beside gold 68.31.2; firma-0534 95.31.3 beside 95.31.4;
   Kita 85.10.1 Krippe at two Kitas (rule 11; firma-0442 85.10.1 is TP:
   Krippe in its own building at another address).
4. **Add-ons to selling (~9).** car dealer financing 66.19.2 + insurance
   66.22.2; antique dealer restoration of own stock 95.24.0 (firma-0595;
   firma-0287 95.24.0 is TP: repairs customers' furniture); steel
   wholesaler storage 52.10.0 (firma-0534 haulier's storage for customers is TP);
   pharmacy 47.74.2 product group; pet shop 47.78.9 product group; drugstore
   photo service 18.12.0; photo lab 47.78.1; artist's prints of own works
   18.12.0; vet nutrition advisor 86.91.2 blood analysis; manufacturer's
   consulting 70.20.0 (hie); rental firm's installation 43.24.0 (firma-0445);
   driving school first-aid course 85.59.9.
5. **Hospitality inside one house (~7).** bar of a restaurant 56.30.3
   (firma-0466, firma-0027, firma-0235); hotel's own restaurant 56.11.1
   (firma-0247); event catering 56.21.0 for a Pension's hall and for firma-0466
   (rep); brewery museum/tour 93.29.9 (firma-0519). Must keep: catering offered
   explicitly (firma-0235, firma-0027), café beside a fabric shop
   (firma-0589), cooking courses and own sauces (firma-0073).
6. **Welfare umbrella / operator mentions (~5).** firma-0220 88.91.9 +
   88.99.3, firma-0563 56.22.0 + 88.91.9, firma-0107 88.99.1: facilities or offers of
   other branches or a mission statement.
7. **Wrong subclass for a real activity (~5, not a rules problem).**
   firma-0251 58.12.0 vs 58.13.0 (weekly), firma-0287 77.39.9 vs 77.22.0,
   firma-0027 93.29.9 vs 93.11.0 (bowling), firma-0519 93.29.9 vs 96.23.0.

### Hypothesis

A short test that each secondary code must pass (own offer to third
parties, a buyable service on its own, presented as an area of its own),
plus one named counter-example line per frequent FP type, cuts types 1-6.
Pool-2 codes get an explicit warning that they were searched blindly and
are often wrong. The TPs worth keeping are mostly cross-division offers
with an own page or heading (funeral service, Trockenbau crew, transport,
CT testing, tent rental, cooking courses), so the test keeps them.

Plan: run multi dev first for each 3.1 variant (cheap), golden dev only
for the candidates worth it, `_rep` for the one I recommend; then port to
2.5-lite as `r1_A_lite_*`.

## 2. Experiments

### E1 `r1_A_rules` (multi dev only, $0.19)

V4 + a three-question test for every secondary code (own offer to third
parties / another business / exact code), typed FP list (associations,
trade sub-services, add-ons to selling, accessories of own products,
hospitality in one house, same activity other object, umbrella operators),
a positive list and a pool-2 warning.

    r1_A_rules  multi: found 57 %  prec 56 %  F1 57 %  xdiv 48 %  main 77 %  codes 1.86  base $1,692 (+222)
    refs:       ret31_pool10p3v2 66/47/55, _rep 68/50/58

- Pool 2: FP 29/26 -> 13, TP 15 -> 15. Clean.
- Pool 1: FP 36 -> 27, TP 42/47 -> 36. Bad trade: lost Lohn finishing
  (zimmerei 16.12.0), industrial coating (firma-0040 25.51.0), own
  furniture making (firma-0010 31.00.9, firma-0287 31.00.6), Hort (88.91.1,
  dropped with the Krippe), firma-0166 71.12.6, firma-0289 26.11.9.
- F1 arithmetic: with TP~60, FP~63, FN~27, cutting k FPs at the cost of j
  TPs raises F1 only when k > 2.5 j. E1 cut ~25 FPs for ~8 TPs: flat.
- Many named FPs were removed (car financing, Hochbau masonry, steel
  storage, restaurant bar, hotel restaurant, association congresses /
  publications, Krippe, CAM software), but several explicitly listed ones
  stayed (Apotheke 47.74.2, Drogerie photo 18.12.0, Dachdecker 43.41.2).

### E2 `r1_A_rules2` (multi dev only, $0.19)

E1 with fixes for its lost TPs: no "Möbel" at Tischlerei, Hort is its own
area, Lohnarbeit for other firms and a shop's own manufacturing / repair
count, test 2 names kinds of activity (trade, manufacturing, repair, ...).

    r1_A_rules2 multi: found 60 %  prec 52 %  F1 56 %  xdiv 51 %  main 77 %  codes 1.99  base $1,723 (+222)

- Pool 1 FP back up to 34 (TP 38): the softer test lets pool-1 FPs back
  without recovering the lost pool-1 TPs (firma-0040, firma-0010, firma-0287
  still lost). Pool 2 still clean (FP 15, TP 16).
- Conclusion: the general test hurts pool 1, the pool-2 strictness is the
  part that pays. Next: keep V4's pool-1 handling, apply the test to pool 2
  only, keep only the typed bullets that are not trade sub-services.

### E3 `r1_A_pool2` (multi dev only, $0.18)

V4 unchanged (its own "Kein eigener Geschäftsbereich" list stays) plus
typed bullets that are not trade sub-services (associations, add-ons to
selling, one house in hospitality, same activity other object, umbrella
operators) and the three-question test for pool-2 codes only.

    r1_A_pool2 multi: found 59 %  prec 57 %  F1 58 %  xdiv 52 %  main 79 %  codes 1.85  base $1,598 (+222)

- Pool 2 FP 13, TP 13. Pool 1 FP 26, TP 38 (base 36 / 42-47).
- Pool 1 still loses TPs present in both base runs: zimmerei 16.12.0,
  firma-0630 47.75.0 (product sale; the add-on bullet), firma-0027 catering
  (hospitality bullet), firma-0166 71.12.6, firma-0107 88.99.9 (umbrella bullet).
- Per pool: pool-2 test removes ~14 FPs for ~1 TP (pays). Pool-1 bullets
  remove ~10 FPs for ~6 TPs (does not pay at F1's 2.5:1 break-even).
  Next: pool-2 test + association bullet only (associations' FPs are mostly
  pool 2), nothing else touching pool 1.

### E4 `r1_A_p2min` (multi dev only, $0.17)

V4 unchanged + association paragraph + the pool-2 test (in the body).

    r1_A_p2min multi: found 63 %  prec 51 %  F1 57 %  xdiv 56 %  main 74 %  codes 2.03  base $1,532 (+222)

- Pool 2 FP 17, TP 15; pool 1 FP 35, TP 40.
- Pool-1 TPs fall even without pool-1 rules (base 42 / 47): partly noise
  (the two base runs differ by 5), partly bleed of the test's wording into
  pool-1 decisions.
- Across E1-E4: pool-2 FP 27.5 (base mean) -> 14.5 (variant mean) at
  pool-2 TP 15 -> 14.75. That is the robust effect. Pool-1 effects are
  within the run-to-run noise.
- Next: put the pool-2 test where it applies, in the header of the pool-2
  block (own runner `run_a.py` replaces run_pools.POOL2_HEADER; one judge
  call as before), prompt body = V4 verbatim.

### E5 `r1_A_p2head` (multi dev only, $0.17; runner `run_a.py --header strict`)

Prompt body = V4 verbatim; the pool-2 heading (`header_strict.txt`) carries
the three-question test with the association and add-on examples.

    r1_A_p2head multi: found 62 %  prec 51 %  F1 56 %  xdiv 52 %  main 76 %  codes 2.06  base $1,502 (+222)

- Pool 1 FP 39 / TP 43 (= base), pool 2 FP 15 / TP 13.
- The header alone cuts ~12 pool-2 FPs but loses ~2 pool-2 TPs and the
  pool-1 FPs stay: F1 flat (56.9 vs base mean 56.7 by the counts).

### Interim conclusion (after E1-E5, $0.89 spent)

All five variants land at F1 56-58 against the base's 55 / 58: the rules
trade recall for precision close to F1's break-even (k FPs cut must
exceed 2.5 x j TPs lost). Precision rises from 47-50 % to 51-57 %; found
falls from 66-68 % to 57-63 %. Best balance: `r1_A_pool2` (prec 57, F1 58,
main 79, 1.85 codes/site). It goes to golden + `_rep`.

### E3 golden: `r1_A_pool2` golden dev ($0.34)

    r1_A_pool2  golden 83.3 %  vs ref +3/-1   (ref 82.3 %, ref_rep 79.8 %)

Golden primary holds. `r1_A_pool2_rep` (multi + golden) started.

### L1 `r1_A_lite_rules` (2.5-lite, multi dev, $0.08)

V3 + a 2.5-lite version of the E1/E2 block: the check for every
secondary (third question changed to "not a second code for the same
activity"), typed bullets incl. 2.5-lite's own FP types (association coded
by the members' trade: Industrieverband -> 25.40.x, Gewerkschaft -> 69.10 /
84.x; a trade's own manufacturing: Tischlerei -> 16.25 / 31.00; maker's own
retail: Bäckerei -> 47.24; school/Kita offers for own pupils), step 1 of
V3 told to list only areas that pass the check.

    r1_A_lite_rules multi: found 49 %  prec 33 %  F1 40 %  xdiv 45 %  main 63 %  codes 2.53  base $730
    lite25_v3       multi: found 52 %  prec 31 %  F1 39 %  xdiv 43 %  main 60 %  codes 2.64  base $640

- FP 117 -> 108, TP 53 -> 53. 2.5-lite hardly reacts to rules: still 2-3
  secondaries on 60 % of sites.

### L2 `r1_A_lite_end` (2.5-lite, multi dev, $0.07)

L1 + output rule in AUSGABE: exactly one secondary code per further listed
area, none for the main area or a represented trade; "most firms have one
or two areas".

    r1_A_lite_end   multi: found 45 %  prec 32 %  F1 37 %  xdiv 36 %  main 65 %  codes 2.36  base $730

- FP 97, TP 46: cuts TPs as fast as FPs. Worse. Confirms KNOWLEDGE: on
  2.5-lite the limit is the judge; prompt rules do not lift its precision
  (B's confidence filter is the lever there).

### L1 golden: `r1_A_lite_rules` golden dev ($0.16)

    r1_A_lite_rules golden 67.5 %  vs lite25_v3 +5/-12 (70.9 %)  -> fails the 1-point rule.

Lost documents are scattered near-miss subclasses (10.71 -> 10.72, Gasthof
-> Pension, 49.41 -> 49.42); the association rule won two (firma-0080,
firma-0613). 2.5-lite (temperature 0) reacts chaotically to the longer
prompt.

### L3 `r1_A_lite_short` (2.5-lite, multi dev, $0.07)

V3 + four short bullets in its own "Kein eigener Geschäftsbereich" list
(no second code for the same activity; no code of the trade an association
represents nor of member services; no offers for own pupils / members; no
add-ons to own selling or own-made parts a trade installs).

    r1_A_lite_short multi: found 49 %  prec 32 %  F1 39 %  xdiv 42 %  main 61 %  codes 2.56  base $651

Flat. No golden run: no multi gain to protect.

### E3 repeat: `r1_A_pool2_rep` (multi + golden, $0.38)

    r1_A_pool2      golden 83.3 % (+3/-1)  found 59  prec 57  F1 58  xdiv 52  main 79  codes 1.85  base $1,603 (+222)
    r1_A_pool2_rep  golden 84.2 % (+5/-1)  found 59  prec 56  F1 57  xdiv 52  main 79  codes 1.86  base $1,604 (+222)
    ret31_pool10p3v2      82.3 %           found 66  prec 47  F1 55  xdiv 59  main 79  codes 2.17  base $1,478 (+222)
    ..._rep               79.8 %           found 68  prec 50  F1 58  xdiv 61  main 76  codes 2.19  base $1,476 (+222)

- Reproducible: two runs within 1 point on every multi metric.
- Mean of two runs vs base mean: golden 83.7 vs 81.0; F1 57.5 vs 56.5;
  precision 56.5 vs 48.5; found 59 vs 67; xdiv 52 vs 60; codes 1.85 vs
  2.18 (annotators 1.8). Prompt +2.3k chars: +$125 per base.
- Cut in both runs (base had it in both): car dealer financing + insurance,
  antique dealer restoration, steel wholesaler storage, pet-shop product
  group, artist's prints, union book publishing, manufacturer consulting,
  CAM software at an engineering firm, welfare umbrella advice, photo
  retail at a photo lab, forest owners' wood marketing, two association
  congresses + seminars, rental firm's installation.
- Lost in both runs: zimmerei 16.12.0 Lohn finishing, Friseur 47.75.0
  product sale, firma-0027 56.21.0 catering, firma-0107 88.99.9.
- Still there in all four runs: Hochbau masonry, Dachdecker 43.41.2,
  Apotheke 47.74.2, Drogerie photo 18.12.0, restaurant bar at firma-0027,
  Kita Krippe (firma-0454), firma-0274 trainer courses.

Total r1-A spend: ~$2.0 of $4 (ledger).

### Free check: same-class post-filter (no API cost)

Dropping secondaries in the same class (NN.NN) or group (NN.N) as the
primary, simulated on the existing results (own simple count, not the
board's): F1 falls by 3-5 points on all four runs (base and r1_A_pool2).
Same-group secondaries are right about as often as the rest; not a lever.

## Final pick

3.1: `r1_A_pool2` (+ `_rep`). 2.5-lite: none (L1 loses 3.4 golden points,
L2/L3 flat or worse).
