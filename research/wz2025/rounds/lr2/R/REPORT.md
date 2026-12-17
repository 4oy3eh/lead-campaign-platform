# lr2 / R report: main code on top of Q (2.5-flash-lite)

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $0.49 of $3. Base `lr1_Q_k1m`.

## What changed
- **Routes.** Q's prompt is unchanged; only documents whose candidates show a conflict get extra text:
  - **T:** any 94.x or 93.19 candidate;
  - **H:** two or more 55.x candidates;
  - **F:** a 01.x candidate in the top 3 plus a 47/10/11 candidate.
- **What a routed document gets:** a short decision list, plus an enum field before `primary_code` with the subclass decisions, e.g. "Hotel ohne Restaurant: 55.10.2".
- **Runner `run_r.py --prefill lr1_Q_k1m`** copies k1m's answer for unrouted documents. That is exact: lite is deterministic.

## Dev

| variant | golden L1 | L2 | L3 | L4 | L5 | vs k1m | multi main L5 | F1 | base $ |
|---|---|---|---|---|---|---|---|---|---|
| lr1_Q_k1m | 90.6 | 88.7 | 81.8 | 79.8 | 76.4 | — | 72.8 | 44 | 539 |
| lr2_R_blk (text blocks only) | 91.1 | 89.2 | 83.3 | 81.8 | 77.8 | +4/−1 | 75.7 | 44 | 549 |
| lr2_R_fld (blocks + fields) | 91.1 | 88.7 | 83.3 | 81.8 | 79.3 | +8/−2 | 72.8 | 42 | 556 |
| lr2_R_fldp (paraphrase) | 91.1 | 89.2 | 83.7 | 82.3 | 79.8 | +8/−1* | 74.8 | 41 | 556 |
| lr2_R_fo (fields only) | 90.1 | 87.7 | 81.8 | 79.3 | 76.8 | +7/−6 | 73.8 | 42 | 544 |
| lr2_R_sec (P's abschnitt field) | 87.2 | 85.7 | 79.8 | 76.4 | 71.9 | +5/−14 | 67.0 | 40 | 561 |

**Findings:**
- The text block and the field only work together.
- P's abschnitt field hurts on top of Q.
- **Still wrong:**
  - the welfare cases, ambiguous both ways;
  - the ticket Verein;
  - hotels with too little text.

## Test (orchestrator)

| variant | golden L1 | L2 | L3 | L4 | L5 | vs k1m | multi main L5 | F1 |
|---|---|---|---|---|---|---|---|---|
| lr1_Q_k1m | 82.5 | 80.9 | 75.8 | 70.6 | 68.0 | — | 68.8 | 39 |
| lr2_R_fld | 84.0 | 82.5 | 76.8 | 71.6 | 68.0 | +4/−4 | 70.3 | 38 |
| lr2_R_fldp | 85.6 | 83.5 | 76.8 | 71.1 | 67.0 | +4/−6 | 69.5 | 39 |

**It does not hold on test.** L1 gains 1.5–3 points, but L5 does not move: the dev gain of +3 at L5 was dev-specific.
