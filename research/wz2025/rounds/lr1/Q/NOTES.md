# lr1 / Q notes: a prompt written for a small model (2.5-flash-lite)

Reference `ret25_snip10` (V3, areas_first, r_snip10, top_k 10, thinking 0).
Budget $3 (agent `lr1-Q`). Dev only.

## 0. Free analysis (no spend)

Tools in this folder: `anal.py VARIANT DATASET` (L5 errors offered / not
offered, L1 confusion counts), `l1list.py VARIANT DATASET` (every L1 error).

Reference on dev: golden L1 87.2, L2 85.2, L3 79.8, L4 76.4, L5 74.4 %;
multi found 45 %, prec 29 %, F1 35 %, 2.67 codes per site (annotators 1.8).

**Where lite loses the Abschnitt (golden dev, 26 L1 errors of 52 L5 errors):**
- 12 of 26 are gold **T** (94 associations, 96 personal services) coded as
  the members' trade or the topic: Verband der Bergbau-/Bauindustrie -> 09.90 /
  KEINER, Kork-Verband -> 16.28, Brauerbund -> 11.05, Kreishandwerkerschaft
  -> 69.20.2, Ingenieurverband -> 71.12, Jagdverband -> 01.70, party ->
  KEINER, Hundeschule -> 85.59. 6 of them have the 94 code not even offered.
- the rest are single cases: shop vs maker (G<->C: Möbel, Fleischerei),
  Garten-Architekt -> GaLaBau, Kunst -> Keramik, firma-0439 -> 94.99.
- multi dev main: 20 L1 errors; 10 are gold T (Verbände as members'
  trade/topic: DGE -> 26.60, Notarkammer -> 69.10, firma-0504 -> 86.92,
  Verband Tanz -> 90.20, VÖV -> 65.11), 4 G->C/N (shop coded as maker
  or designer: Reifen -> 22.11, Raumausstatter -> 31.00 / 74.13).
- golden dev has 44 association documents (94): lite 28 right, 3.1 32.
- 11 of 52 golden L5 errors have the gold code not offered at all.

**Where lite loses multi precision** (B's analysis, confirmed on
ret25_snip10 `errors.py --kind fp`): secondaries on most single-activity
sites; sub-trades and the products a trade installs (Hochbau -> 43.91 /
43.99, Zimmerei -> 16.23 / 16.27, heating installer -> 16.26 / 26.11 for
pellets and PV modules), own-product sale (Bäckerei -> 47.24), sibling codes
(Make-up -> 96.21), add-ons (antiques + restoration 95.24, dealer + 46.71),
school -> 88.91.1 / 85.51 / 85.52.

## Design of the prompt (`q_*.txt`), before the first paid run

Hypothesis: lite drowns in V3's long rule text (and every edit to it
reshuffles its primary). A compact prompt with (a) one sentence the model
must write about *who* runs the site before it picks a code, (b) four short
"Merksätze" and (c) mostly invented examples whose answer has **no**
secondary code, should
- fix the T confusions (the "wer" sentence names "Verband von ..." before
  the code, and the first Merksatz maps that onto 94.11 / 94.12 / 94.99 /
  93.12);
- cut secondaries on single-activity sites (examples show the empty list as
  the normal case);
- keep recall through a quote before each secondary code (B's `--sec-quote`
  was the only structure that raised lite's precision without a filter).

Layout: short task -> candidates -> document -> decision steps, Merksätze,
examples, answer order **at the end** (closest to generation; a small model
weights the end of the prompt most).

Answer schema (own runner `run_q.py`, one call per document, production-
viable): `wer` (one sentence: kind of organisation, what, for whom) ->
`primary_code` -> `primary_evidence` -> `primary_confidence` ->
`secondary_codes` [{`zitat`, `code`, `confidence`}] -> `language_mismatch`.
Raw answers are logged in `raw/` so confidence floors can be scored offline
for free (`sim.py`).

Examples are invented, never copied from dev/test documents; codes are
written with their titles where the code is unambiguous (94.x, 93.12).

Planned variants (max 5):
1. `lr1_Q_k1`: the compact prompt + the schema above.
2. ablations / fixes depending on 1 (e.g. without the `wer` field, or with a
   floor `>= mittel` on secondaries, simulated first).

## Experiment log

### E1 `lr1_Q_k1` (compact prompt `q_k1.txt` + `run_q.py`), paid $0.175

    variant        golden    n   vs ref |  found  prec   F1  xdiv  main codes |   $/doc  base $
    lr1_Q_k1        76.4%  203  +18/-14 |    47%   35%  40%   42%   73%  2.19 | 0.00057   539
    ret25_snip10    74.4%  203          |    45%   29%  35%   40%   64%  2.67 | 0.00066   622

    levels         golden  L1     L2     L3     L4     L5   | multi  L1     L2     L3     L4     L5
    lr1_Q_k1        203   90.6%  88.7%  81.8%  79.8%  76.4% |  103  90.3%  85.4%  80.6%  77.7%  72.8%
    ret25_snip10    203   87.2%  85.2%  79.8%  76.4%  74.4% |  103  80.6%  77.7%  70.9%  68.0%  64.1%

- Gains at every level on both sets; multi main +12/-3 (64 -> 73 %), golden
  L1 +3.4. F1 +4.9 with golden L5 +2.0: meets the "+4 F1" bar on its own.
- Cheaper: $539 per base vs $622 (shorter prompt, fewer secondaries).
- Associations: golden 94 right 36/44 (ref 28, 3.1 ret31_snip10 32).
  Non-94 golden 119/159 vs ref 123. Predicted 94 where gold is not: 5 (ref 3).
- Golden flips +18/-14. Wins: 8 Verbände (firma-0210, firma-0124,
  firma-0513, firma-0242, firma-0613, firma-0202, firma-0036,
  FDP-OV), shop vs maker (firma-0601, firma-0518,
  firma-0437, firma-0034), firma-0174, firma-0269.
  Losses: hospitality jitter (firma-0175, firma-0340, firma-0574,
  firma-0035), farm with Hofladen -> 47.21 (firma-0022), Weingut ->
  11.02 (firma-0507), wholesale -> retail (firma-0610), firma-0291
  -> 13.92, TheaterGemeinde Verein -> 94.99.2 (over-fire), firma-0303 -> 65.12,
  Makler -> Vertreter.
- Secondary floors (raw log, free, `sim.py`, bootstrap vs ret25_snip10):
  all F1 40.1 % (+4.9 [-1.5, +10.7]); **>= mittel F1 44.0 % (+8.7 [+2.1,
  +14.7]), 0.99 sec/site**; hoch 24 %.

### E2 `lr1_Q_k1nw` (ablation: k1 without the `wer` step and field; `--no-wer`), paid ~$0.17

    lr1_Q_k1nw      74.9%  203  +14/-13 |    43%   29%  34%   37%   69%  2.31 | 0.00055   527
    levels          203   90.1%  88.2%  81.8%  77.3%  74.9% |  103  87.4%  84.5%  76.7%  73.8%  68.9%
    floors: all F1 34.3 %; >= mittel 38.4 % (1.03 sec/site); hoch 19.6 %

- The Merksätze + examples alone carry most of the golden L1 gain (90.1 vs
  87.2), but L5 falls back to the reference (74.9) and F1 to 34 %.
- **The `wer` sentence is worth +6 F1, +4 multi main, +1.5 golden L5** (one
  run each; lite is deterministic, but any edit moves 0-9 documents).
- k1's secondaries often repeat the primary code (dropped by the parser) and
  associations still get their topics as secondaries (VÖV -> 65.11, ver.di ->
  69.10.3, Waldbesitzer -> 02.40, Handwerkskammer -> 47.52 / 46.14), schools
  their AGs (85.51), Apotheke its add-ons.

Next, E3 `lr1_Q_k2` = k1 + three targeted edits:
1. Verband bullet: topics and members-only services get no code, also not
   as a secondary.
2. Own production + own sale (Hofladen, Filialen) -> code of the production
   (fixes firma-0022-type losses, matches the guideline's ancillary rule).
3. Offers of a school, Kita or club for its own pupils / members (AGs,
   Kurse, Ganztag) get no code.

### E3 `lr1_Q_k2` (k1 + the three edits above), paid ~$0.18

    lr1_Q_k2        76.4%  203  +19/-15 |    38%   29%  33%   35%   73%  2.17 | 0.00058   549
    levels          203   89.7%  88.2%  81.8%  79.8%  76.4% |  103  90.3%  85.4%  79.6%  76.7%  72.8%

- Golden and multi main as k1 (k1 vs k2: +2/-2 golden). The primary is stable.
- **F1 falls 40 -> 33 %.** Edit 1 works (VÖV, Systemgastronomie,
  Waldbesitzer, Notarkammer, ver.di lose their topic codes), but right
  secondaries elsewhere vanish (firma-0473 PV, makeup courses, Pferdehof,
  Krippe) and crafts gain FPs (Steinmetz -> 96.30, florist -> 81.30).
  Rule 3 did not stop the Grundschule's AGs.
- **Lite's F1 moves by ±5-7 points between near-identical prompts** (k1 40,
  k1nw 34, k2 33): k1's +5 F1 can be a lucky draw. The main-code gain is
  stable across all three prompts (golden L1 89.7-90.6 vs 87.2; multi main
  68.9-72.8 vs 64.1).

Free post-processing (`post.py`, raw logs), F1:

    variant  all    >=mittel  >=mittel + no 94 secondary under a 94 primary  >=mittel + no secondary under 94
    k1       40.1   44.0      44.7                                          45.7
    k2       33.0   37.2      37.4                                          36.5
    k1nw     34.3   38.4      38.6                                          40.7

- The `>= mittel` floor adds +3.9 / +4.2 / +4.1 on all three: consistent.
  The 94 rules are small and inconsistent.

Next, E4 `lr1_Q_k1p`: k1 paraphrased (same content, other wording, examples
reordered and renamed) to test whether k1's F1 is luck.

### E4 `lr1_Q_k1p` (k1 paraphrased, examples reordered/renamed), paid ~$0.18

    lr1_Q_k1p       75.9%  203  +20/-17 |    40%   37%  38%   40%   66%  2.02 | 0.00057   543
    levels          203   90.6%  88.7%  82.3%  78.8%  75.9% |  103  88.3%  83.5%  78.6%  74.8%  66.0%
    floors: all F1 38.4 %; >= mittel 40.6 % (0.87 sec/site)

- Golden L1-L5 like k1 (k1 vs k1p +9/-8). Multi main 66 % (k1 73 %),
  F1 38 % (k1 40 %). The golden gain is robust to rewording; multi main
  and F1 move with the wording.

### E5 `lr1_Q_k1m` (k1 run again with `--sec-floor mittel`), paid ~$0.18

    lr1_Q_k1m       76.4%  203  +18/-14 |    47%   41%  44%   42%   73%  1.99 | 0.00057   539
    levels          203   90.6%  88.7%  81.8%  79.8%  76.4% |  103  90.3%  85.4%  80.6%  77.7%  72.8%

- Deterministic: golden identical to k1 (+0/-0), raw multi identical; the
  floor gives the simulated F1 44.0 % (bootstrap vs ref +8.7 [+2.1, +14.7]).
- Paired: golden L5 +18/-14 (p 0.60), golden L1 +13/-6 (p 0.17), multi
  main +12/-3 (p 0.035); vs lite25_v3 golden +28/-17 (p 0.14).

## Summary of the family (dev)

| prompt | golden L1 | L5 | multi main | F1 | F1 >= mittel |
|---|---|---|---|---|---|
| ret25_snip10 (ref) | 87.2 | 74.4 | 64.1 | 35.3 | 36.0 (B) |
| k1 | 90.6 | 76.4 | 72.8 | 40.1 | 44.0 |
| k1p (paraphrase) | 90.6 | 75.9 | 66.0 | 38.4 | 40.6 |
| k2 (k1 + 3 rules) | 89.7 | 76.4 | 72.8 | 33.0 | 37.2 |
| k1nw (no `wer`) | 90.1 | 74.9 | 68.9 | 34.3 | 38.4 |

Spent $0.89 of $3.
