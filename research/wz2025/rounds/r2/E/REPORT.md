# r2 / E report: 2.5-lite, last try

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $0.85 of $2. Runner `run_e.py`: C's per-candidate notes plus B's `--sec-quote` / `--sec-floor`, still one call per document. `sim.py` scores the confidence floors offline; `gdiff.py` lists golden flips.

## Dev board (reference lite25_v3)

| variant | golden | vs ref | found | prec | F1 | codes | base $ |
|---|---|---|---|---|---|---|---|
| lite25_v3 | 70.9 % | — | 52 % | 31 % | 39 % | 2.64 | 640 |
| r2_E_n94 (V3 + C's 94 notes) | 72.4 % | +6/−3 | 49 % | 33 % | 40 % | 2.55 | 648 |
| r2_E_n94_secq_m (+ quote, drop `niedrig`) | 70.9 % | +6/−6 | 46 % | 42 % | 44 % | 2.10 | 673 |
| r2_E_n94b (corrected 94 notes: 94.99.3/.4, "not the members' trade", 94.20, 93.19) | 72.4 % | +7/−4 | 49 % | 30 % | 38 % | 2.67 | 654 |
| r2_E_n94b_zw ("im Zweifel keinen Sekundärcode") | 71.9 % | +7/−5 | 49 % | 32 % | 39 % | 2.55 | 654 |

## Findings
- **The 94 notes lift dev associations from 24 to 29 of 44.** Any prompt edit moves 0–9 other golden documents, mostly shops: 2.5-lite's primary jitter.
- **The `hoch` filter's +6 on V3 turns negative** once a note changes how lite labels its confidence: unstable.
- **Lite ignores rule text about secondaries** (1.69 → 1.56 per site).
- **Free post-processing:** drop secondary 94 codes when the primary is 94. Simulated +0.1 to +1.5 F1; recall never drops.
- **C's 94.99 note has catalog slips** (consumer organisations 94.99.3, youth 94.99.4); `n94b.json` corrects them. Port to 3.1's notes.
- **Recommendation (the agent's):**
  - stop prompt work on 2.5-lite;
  - test `r2_E_n94b`, expecting at most +1–2 golden.

## Test (orchestrator; `run_e_orch.py`)

| variant | golden | vs lite25_v3 | found | prec | F1 |
|---|---|---|---|---|---|
| lite25_v3 | 63.4 % | — | 50 % | 35 % | 41 % |
| r2_E_n94 | 61.3 % | +7/−11 | 46 % | 29 % | 35 % |
| r2_E_n94b | 63.9 % | +9/−8 | 46 % | 29 % | 36 % |

**No gain on test,** although test has 52 association documents against dev's 44. F1 falls. 2.5-lite's prompt work is closed.
