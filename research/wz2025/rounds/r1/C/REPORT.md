# r1 / C report: examples and definitions

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $2.93 of $3 (agent r1-C). All 3.1 variants build on `r1_A_pool2.txt`.

## What changed
- **`r1_C_defs`:** a 4.7k-character block with the separating criterion of each confused family:
  - 94 by members;
  - 46 vs 47;
  - maker vs shop;
  - 41/43 sub-trades;
  - the same activity for another object;
  - 55/56, 73/74, 85.
- **`r1_C_notes`:** the same content as per-code notes (`notes.json`, 29 keys).
  - `run_c.py` adds "Abgrenzung: …" under every candidate whose code or prefix has a note, plus one sentence in rule 4: the note beats the title.
  - Still one judge call per document. In production this is a static dict next to the code descriptions.
- **`r1_C_shots`:** ten invented contrastive examples (`block_shots.txt`).
- **`r1_C_both`:** shots plus notes.
- **2.5-lite:**
  - `r1_C_lite_notes`: V3 plus all notes;
  - `r1_C_lite_n94`: V3 plus the four 94.x notes, golden only.

## Dev board (3.1, pool base; pool variants add $222)

| variant | golden | found | prec | F1 | main | codes | base $ |
|---|---|---|---|---|---|---|---|
| ret31_pool10p3v2 / _rep | 82.3 / 79.8 % | 66 / 68 % | 47 / 50 % | 55 / 58 % | 79 / 76 % | 2.17 | 1,478 |
| r1_A_pool2 / _rep | 83.3 / 84.2 % | 59 % | 57 / 56 % | 58 / 57 % | 79 % | 1.85 | 1,603 |
| r1_C_defs | 83.3 % | 62 % | 57 % | 60 % | 81 % | 1.90 | 1,999 |
| r1_C_notes / _rep | 83.3 % / – | 61 / 60 % | 59 / 57 % | 60 / 58 % | 80 % | 1.86–1.90 | 1,653 |
| r1_C_shots | 81.3 % | 64 % | 60 % | 62 % | 75 % | 1.89 | 1,747 |
| r1_C_both / _rep | 82.8 % / – | 61 / 60 % | 60 / 66 % | 60 / 63 % | 83 / 81 % | 1.75–1.83 | 1,800 |

2.5-lite:
- `r1_C_lite_notes`: golden 70.0 % (+6/−8), F1 37 %.
- `r1_C_lite_n94`: golden 72.4 % (+6/−3 against lite25_v3, one run).

## Cases
- **Fixed by notes or definitions, where A's rules failed in all four runs:**
  - masonry 43.91.0 at `firma-0029.example`;
  - 47.74.2 at a pharmacy;
  - Raumausstatter 74.13 → 47.53;
  - design 74.12 at a full-service agency, where PR 73.30 is now found;
  - golden 94 subclasses (firma-0432, firma-0392, firma-0036).
- **Over-firing:**
  - the generic maker sentence in the 47 note: firma-0147 → 10.71, firma-0091 → 10.51;
  - the Wohlfahrt clause: firma-0433 → 94.99.9.

  Both should be removed.
- **The shots alone push associations to 94.12**, which costs 2 golden points; the notes restore most of it.
- **Resistant to everything:**
  - Dachdecker + 43.41.2, Zimmerei + 16.23 / 43.23, firma-0344 68.32.2, the Krippe;
  - the four 55.x golden documents, which are genuinely ambiguous.
- **Retrieval misses:** firma-0020 (94.11.0 not offered), firma-0154 (94.12.0 only in pool 2).
- **2.5-lite:**
  - the 94 notes fix associations coded by trade;
  - the generic 46/47 notes cost 8 shop documents;
  - its secondaries do not change.

## Recommendation (the agent's)
- To test: `r1_C_both`, plus `r1_C_notes` as the cheap option (+$45 per base).
- **Next round:**
  - trim `notes.json`: drop the generic 46/47 prefix notes, the maker sentence and the Wohlfahrt clause; add 93.19.0 for sports associations;
  - 2.5-lite: run `r1_C_lite_n94` on multi plus a golden repeat, and combine it with B's confidence filter;
  - put further neighbour definitions (55.x, 85.10, 68.3x) in notes, not in the prompt.

## Test (orchestrator; runner `run_c_orch.py`, a copy of `run_c.py` that accepts test)

| variant | golden | vs r1_A_pool2 | found | prec | F1 | xdiv | main | codes | base $ |
|---|---|---|---|---|---|---|---|---|---|
| r1_A_pool2 / _rep | 72.2 / 73.7 % | — | 58 % | 50 % | 54 / 54 % | 50 / 51 % | 76 / 75 % | 1.86–1.90 | 1,598 |
| r1_C_both / _rep | 71.6 / 72.7 % | +6/−7, +8/−7 | 56 / 61 % | 57 / 62 % | 57 / 61 % | 50 / 52 % | 74 % | 1.80 | 1,791 |
| **r1_C_notes / _rep** | 72.7 / 72.7 % | +6/−5 | 58 / 62 % | 58 / 58 % | **58 / 60 %** | 51 / 55 % | 76 / 73 % | 1.80–1.87 | **1,647** |
| ref31_v4 | 70.1 % | | 57 % | 48 % | 52 % | 45 % | 73 % | 1.96 | 1,353 |

**It held on test.** The notes alone are as good as notes plus shots at $145 less per base: F1 +4–6 points over A, +6–8 over V4.
