# lr2 / S report: secondaries (F1) for 2.5-flash-lite on top of `lr1_Q_k1m`

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $0.67 of $3.

## Findings (dev)
- **Prompt-side ideas all failed, each on two paraphrases:**
  - a free-text offers list: lite enumerates everything;
  - confidence definitions;
  - per-candidate notes.
- **Free simulations that failed:**
  - secondaries only when the candidates span several sections;
  - lexical quote matching;
  - keeping only other divisions;
  - caps;
  - dropping same-sector codes.
- **What worked on dev:** primary-keyed post-processing filters (`sim_rules.py --rules all2`):

  | primary | secondaries dropped |
  |---|---|
  | 94.x | all except 85.59 / 85.40 |
  | 93.1 | 85.51 and 94.x |
  | school | 85.5, 88.9, 93 |
  | 47 | a second 47 |
  | 55 | 56, 93, 96.2 |
  | 56.1 | 56.3 |

  On dev: F1 +5.4 on k1m and +3.9 on its paraphrase; on all 20 stored lite variants +3.0 to +7.6. Golden is unchanged by construction.
- **Remaining:**
  - false codes are mostly trade sub-services;
  - 30 of 87 dev activities are not among the candidates, which caps recall at 66 %.

## Test (orchestrator, free simulation on stored results)

| variant | F1 | with the filters |
|---|---|---|
| lr1_Q_k1m | 38.9 % | +0.6 |
| o_lite_k1pm | 37.7 % | +0.4 |
| ret25_snip10 | 38.9 % | +1.5 |
| lite25_v3 | 40.9 % | −0.1 |
| ret31_snip10 (3.1) | 50.4 % | +1.8 |
| ref31_v4 (3.1) | 52.2 % | −1.2 |

**It does not hold on test.** The rules were chosen after reading dev errors, and the test half has fewer of those cases.
