# lr2 / S notes: secondaries (F1) for 2.5-flash-lite on top of lr1_Q_k1m

Base: `lr1_Q_k1m` (prompt `rounds/lr1/Q/q_k1.txt`, r_snip10, top_k 10, runner
`rounds/lr1/Q/run_q.py --sec-floor mittel`). Paraphrase check: `lr1_Q_k1p`
(+ floor mittel, = orchestrator's `o_lite_k1pm`). Budget $3.

## Session 1 (stopped before any paid run)
Left `dump.py` (print each multi dev site: gold, primary, secondaries) and
`feat.py` (precision of secondaries by feature). Spent $0.

## Session 2 — analysis (free)

Dev base numbers (board): k1m golden L1 90.6 / L5 76.4, multi main L5 72.8,
F1 44 (found 47, prec 41, 1.99 codes/site). k1p + floor (sim): F1 40.6
(found 39, prec 42).

- multi dev: 103 sites, 45 with gold secondaries, 87 gold "other" codes;
  only 57 of 87 (66 %) are among the r_snip10 top 10: recall ceiling 66 %.
- k1 raw secondaries by own confidence: hoch 12 (92 % right), mittel 90
  (34 %), niedrig 21 (5 %). k1p: hoch 10 (70 %), mittel 80 (39 %),
  niedrig 16 (6 %). `mittel` is where the false codes are.
- Precision does not depend on: primary right or wrong (34/35 %), relation to
  the primary (27–45 %, small n), zitat found in the document (almost always).
- False secondaries in k1 (reading the dump), grouped:
  - **associations** (primary 94.x or gold 94.x): codes for the topics they
    talk about (insurance at an insurers' association, energy at a solar
    association, Heimat-Shoppen card at a Kreishandwerkerschaft, lawyers at a
    union); the only right secondaries at 94.x sites are 85.59.x training
    (firma-0593, firma-0323, firma-0504, firma-0577);
  - **trade sub-services**: masonry / 43.42.9 at Hochbau, 33.11 at
    Industrieofenbau, 25.12 + 43.32.2 at Stahlbau, 27.32 at firma-0289,
    31.00.5 at Raumausstatter;
  - **one house in hospitality**: hotel spa + restaurant, restaurant bar
    56.30.3, eventlocation → 56.21;
  - **shop add-ons**: pharmacy 47.74.2/86.x, drugstore photo, artist prints;
  - **school AGs / Ganztag** at a primary school.

## Plan
Free first (post-processing simulated on the existing k1 and k1p raw logs; the
primary cannot change, golden stays identical):
1. router: secondaries only for documents whose candidates span several
   Abschnitte;
2. secondaries only when the zitat matches the candidate's own text
   (title / Umfasst) lexically;
3. association rule: primary 94.x → drop all secondaries except 85.x
   (GUIDELINE rules 4, 12) — motivated by the guideline, check on both
   paraphrases.
Paid (each on two paraphrases):
4. a "weitere_angebote" free-text list before secondary codes (new schema);
5. per-candidate secondary notes for the codes lite over-codes.

## Free simulations (sim_s.py on raw logs, all with floor mittel)

| rule | k1 (=k1m) F1 | k1p+floor F1 | k2 | k1nw |
|---|---|---|---|---|
| base (floor mittel) | 44.0 | 40.8 | 37.2 | 38.6 |
| router: candidates span >= 2 Abschnitte (top 10 / 5 / 3) | 43.6 / 40.0 / 37.4 | 40.1 / 37.1 / 33.7 | | |
| zitat matches the candidate's title/Umfasst (6-letter stems) | 40.0 | 39.3 | 35.7 | 37.6 |
| the same plus Stichwörter | 43.6 | 39.8 | 37.4 | 38.5 |
| secondary outside the primary's division (or hoch) | 37.1 | 37.0 | | |
| cap 2 / cap 1 secondaries (sim_rules, codes) | 41.6 / 38.2 | | | |

- The router is useless: nearly every document's 10 candidates span several
  Abschnitte (span10 removes 3 codes).
- Lexical quote–candidate matching removes as many right codes as false ones.

## Exp 1 (paid): `lr2_S_ang` / `lr2_S_angp` — free-text offers list

Prompt = q_k1 (resp. q_k1p) with item 4 replaced by `weitere_angebote`
(short names of further offers a customer can buy alone; not trade parts,
not house parts, not member/pupil/patient offers, not topics; usually empty)
and item 5 `secondary_codes` with `angebot` + `zitat` + `code`, at most one
code per offer. Runner `run_s.py --offers --sec-floor mittel --require-offer`.
Multi dev only ($0.064 + $0.066):

| variant | found | prec | F1 | main L5 | codes |
|---|---|---|---|---|---|
| lr1_Q_k1m (base) | 47 | 41 | 44 | 73 | 1.99 |
| lr2_S_ang | 41 | 37 | 39 | 69 | 2.04 |
| lr2_S_angp | 38 | 33 | 35 | 70 | 2.08 |

**Failed.** The list invites enumeration: 217 / 212 offers on 103 sites, only
20 / 18 sites with an empty list (58 have no gold secondary). Multi main
also fell 4 points. Golden not run (no point). Not pursued.

## Free: primary-keyed guideline filters (sim_rules.py, stored codes of 16 lite variants)

Filters (drop a secondary when):
- `assoc`: primary 94.x and secondary not 85.x (GUIDELINE: member services are
  ancillary; a named public academy, 85.59, is coded — rule 4);
- `shop`: primary 47 and secondary 47 (rule 2, one shop one retail code);
- `hotel`: primary 55 and secondary 56 / 93 / 96.2 (one house);
- `resto`: primary 56.1 and secondary 56.3 (a restaurant's own bar);
- `school`: primary 85.2/85.3 and secondary 85.5 / 88.9 / 93 (offers to own pupils);
- `all`: the five together.

F1 change (codes as stored): assoc +1.1…+4.8 on every one of 16 variants;
the small ones +0…+0.7 each; `all` +2.7…+6.8 on all 16.
With floor mittel on raw logs: k1m 44.0 → 48.8 (+4.8), k1p+floor 40.8 → 43.9
(+3.1), k2 +3.0, k1nw +3.9, ang +4.9, angp +4.1. Golden unchanged by
construction (only secondaries are filtered). Removed 21 / 15 codes on
k1m / k1p, 1 right one each.

## Exp 2 (paid): `lr2_S_conf` / `lr2_S_confp` — anchored confidence for secondaries

Item 4 of q_k1 / q_k1p gets a definition of the secondary confidence:
hoch = own section/page/name/prices; mittel = clearly named own offer;
niedrig = part of the main activity (trade, house, shop), members/pupils/
patients only, or only mentioned. Floor mittel. Multi dev ($0.060 + $0.063):
F1 40.1 / 40.9 (base 44.0 / 40.8); multi main L5 68.9 / 64.1 (base 72.8 / 66.0).
Lite labels more codes `hoch` (33 / 18, precision 67 / 78 %) but hardly any
`niedrig` (15 / 24). `hoch` only: F1 37 / 29. **Failed**; golden not run.

## Exp 3 (paid): `lr2_S_nt` / `lr2_S_ntp` — per-candidate notes on over-coded secondaries

Q's prompts unchanged + `notes_s.json` (7 notes: 85.51, 43.32, 43.91, 74.12,
69.10, 47.74, 31.00.5, all "als Zweitcode nicht …", from codes that were
false in all four Q logs). Touches 36 golden / 27 multi dev documents.
Multi dev ($0.060 + $0.060): F1 42.8 / 42.2 (base 44.0 / 40.8): −1.2 / +1.4.
With the primary-keyed filters: 47.8 / 45.6 against 49.4 / 44.7 without notes.
Multi main L5 72.8 / 65.0 (2 / 1 primaries changed). **A wash**; golden not run.

## Free: more primary-keyed filters (sim_rules.py, 20 lite variants)

- `assoc2` (94 keeps only 85.59 / 85.40) ≥ `assoc` everywhere (+0…+0.4);
- `club` (93.1 drops 85.51 / 94) +0.0…+0.4;
- `all2` = assoc2 + club + shop + hotel + resto + school: +3.0…+7.6 F1 on all
  20 variants (vs +2.7…+6.8 for `all`).
- Tried and rejected (sim_s.py, floor + all2 + …): dropping `mittel`
  secondaries in the same sector as the primary (F→F `trade`: −0.5…−0.7;
  C→C `make`: −0.3…−1.5 F1). Same lesson as r1/A: rules on the primary's
  neighbours cost as many right codes as false ones.

## Exp 4 (paid): `lr2_S_pp` / `lr2_S_ppp` — the filters as real variants

Q's prompt and schema unchanged (q_k1 / q_k1p), `run_s.py --sec-floor mittel --pp`.
All 107 multi answers byte-identical to Q's raw logs (deterministic), so
golden is identical by construction (checked: +0/−0 against k1m and k1p).
Cost $0.031 + $0.031 multi, $0.115 + $0.116 golden.

| variant | golden L1 | L2 | L3 | L4 | L5 | multi main L1 | L5 | found | prec | F1 | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| lr1_Q_k1m | 90.6 | 88.7 | 81.8 | 79.8 | 76.4 | 90.3 | 72.8 | 47 | 41 | 44.0 | 1.99 | 539 |
| **lr2_S_pp** | 90.6 | 88.7 | 81.8 | 79.8 | 76.4 | 90.3 | 72.8 | 47 | 52 | **49.4** | 1.77 | 539 |
| k1p + floor (sim) | 90.6 | 88.7 | 82.3 | 78.8 | 75.9 | 88.3 | 66.0 | 39 | 43 | 40.8 | | 543 |
| **lr2_S_ppp** | 90.6 | 88.7 | 82.3 | 78.8 | 75.9 | 88.3 | 66.0 | 39 | 51–52 | **44.4–44.7** | 1.69 | 543 |

F1 +5.4 (k1m) / +3.9 (k1p, same sim method; board 44.4 vs 38.4 without floor).
Removed: 23 codes on k1m (22 false), 18 on k1p (17 false); the two "right"
ones removed are gold MAIN codes sitting in a secondary slot behind a wrong
primary (firma-0165 47.76.2, firma-0152 94.11.0) — no gold
secondary activity is lost on either paraphrase.
Bootstrap (sites, 4000 draws) pp vs k1m +5.4 [+2.7, +9.0] — optimistic: the
rules were chosen after reading dev errors.

Spent so far: $0.668 of $3.

## Wrap-up
- Recommendation: `lr2_S_pp` (and `lr2_S_ppp` as the paraphrase) to test. Free on
  test: the filter needs only the stored codes, so
  `python research/wz2025/rounds/lr2/S/sim_rules.py lr1_Q_k1m o_lite_k1pm --rules all2 --split test`
  (orchestrator only) gives the test F1 without a call.
- Not fixable by the filters: trade sub-services (firma-0029 43.91, Stahlbau
  25.12/43.32, Zimmerei 16.27/43.32) — notes and sector filters both fail;
  and 30 of 87 gold activities are not among the candidates (firma-0538's
  Bestattungen: 96.30.1 not offered, lite tags the quote with 47.55.1 / 46.83.2).
- Total spent: $0.668 of $3.
