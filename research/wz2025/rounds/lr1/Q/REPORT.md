# lr1 / Q report: a prompt written for a small model (2.5-flash-lite)

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $0.88 of $3.

## The prompt `q_k1.txt`
Written from scratch, German, 4.2k characters (V3: 6.1k):
- **A `wer` sentence first:** what kind of organisation runs the site, what it offers, to whom.
- **Five Merksätze:**
  - an association, chamber, Verein or party is coded as itself, never by the members' trade;
  - retail, manufacturing and repair are different codes;
  - brokering for others gets the brokering code;
  - one trade is one code;
  - read the "Umfasst NICHT" notes.
- **Eight invented examples,** six of them with no secondary.
- **The instructions come after the candidates and the document.**
- **Fixed answer order:** wer → primary → evidence → confidence → secondaries {zitat, code, confidence}.

Runner `run_q.py`, one call per document; `--sec-floor mittel` drops secondaries marked `niedrig`.

## Dev (reference `ret25_snip10`)

| variant | golden L1 | L2 | L3 | L4 | L5 | vs ref | multi main L5 | F1 | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|---|
| ret25_snip10 | 87.2 | 85.2 | 79.8 | 76.4 | 74.4 | — | 64.1 | 35 | 2.67 | 622 |
| lr1_Q_k1 | 90.6 | 88.7 | 81.8 | 79.8 | 76.4 | +18/−14 | 72.8 | 40 | 2.19 | 539 |
| lr1_Q_k1m (+ floor) | 90.6 | 88.7 | 81.8 | 79.8 | 76.4 | +18/−14 | 72.8 | 44 | 1.99 | 539 |
| lr1_Q_k1p (a paraphrase) | 90.6 | 88.7 | 82.3 | 78.8 | 75.9 | +20/−17 | 66.0 | 38 | 2.02 | 543 |
| lr1_Q_k2 (+ 3 rules) | 89.7 | 88.2 | 81.8 | 79.8 | 76.4 | +19/−15 | 72.8 | 33 | 2.17 | 549 |
| lr1_Q_k1nw (no `wer`) | 90.1 | 88.2 | 81.8 | 77.3 | 74.9 | +14/−13 | 68.9 | 34 | 2.31 | 527 |

## Findings
- **The main-code gain survives rewording.** The fix is in the associations: 36 of 44 right, against 28 for the reference and 32 for 3.1.
- **Lite's F1 moves ±4–7 points between near-identical prompts.** The `>=mittel` floor helps on every prompt (+2 to +4).
- **Broken:**
  - a ticket service club (82.40.1 → 94.99.2);
  - a farm with a Hofladen (01.13 → 47.21).
- **Not fixable by the prompt:** 6 of 26 golden L1 errors have no 94 code among the candidates.

## Test (orchestrator)

| variant | golden L1 | L2 | L3 | L4 | L5 | vs ref | multi main L1 | L5 | F1 | prec | base $ |
|---|---|---|---|---|---|---|---|---|---|---|---|
| ret25_snip10 | 80.4 | 78.9 | 73.2 | 68.6 | 64.9 | — | 76.6 | 60.9 | 39 | 33 | 631 |
| lr1_Q_k1 | 82.5 | 80.9 | 75.8 | 70.6 | 68.0 | +16/−10 | 82.8 | 68.8 | 37 | 32 | 545 |
| **lr1_Q_k1m** | 82.5 | 80.9 | 75.8 | 70.6 | **68.0** | +16/−10 | 82.8 | **68.8** | 39 | 36 | **545** |
| o_lite_k1pm (paraphrase + floor) | 83.5 | 82.0 | 76.3 | 71.1 | 67.5 | +13/−8 | 82.8 | 67.2 | 38 | 38 | 542 |

**It held on test:**
- golden L5 +3.1, L1 +2.1;
- multi main +8 points;
- the paraphrase replicates it;
- 14 % cheaper.

F1 is flat.
