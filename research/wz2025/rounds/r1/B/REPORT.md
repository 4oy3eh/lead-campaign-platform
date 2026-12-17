# r1 / B report: structure and settings, and 2.5-lite's ceiling

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $2.38 of $3 (agent r1-B).

## Findings (dev)
- lite25_v3 adds secondaries on 42 of the 58 sites with no further activity. Its precision is ~30 % at every position and in every division, so capping the count loses (cap 1: F1 29 %, cap 2: 35.5 %, none: 38.9 %).
- Its own per-secondary confidence is the strongest signal: precision `hoch` 63 %, `mittel` 26 %, `niedrig` 10 %. Keeping only `hoch` is not robust across candidate sets (+6.0 to −5.6 F1); dropping only `niedrig` was positive almost everywhere.
- A verbatim quote before each secondary code: F1 38.9 → 42.5 %. Part of this is a quirk: lite repeats its primary in secondary slots more often, and the parser drops those.
- Gated yes/no checks per area do not work: 172 of 197 areas were answered "own offer yes, part of main no". Lite justifies its own codes. The rewritten prompt cost 3.4 golden points.
- Settings do not fix lite:
  - thinking 512 gives more codes at the same precision and +23 % cost;
  - top_k 8, `r_snip10` and pools all stay at F1 35–36 %.
- 3.1 thinking low: +31 % list price (+$458 per base), F1 53 % against 55 / 58 / 57 at minimal. Keep minimal. A confidence filter does not help 3.1.
- 2.5-lite at temperature 0 is deterministic: a rerun reproduced multi exactly.

| variant (dev) | golden | vs ref | found | prec | F1 | codes | base $ |
|---|---|---|---|---|---|---|---|
| lite25_v3 | 70.9 % | — | 52 % | 31 % | 39 % | 2.64 | 640 |
| r1_B_lite_secq_m (quote per secondary, drop `niedrig`) | 70.9 % | +4/−4 | 48 % | 42 % | 45 % | 2.15 | 665 |
| r1_B_lite_conf (V3, keep `hoch` only) | 70.9 % | +0/−0 | 34 % | 64 % | 45 % | 1.40 | 640 |
| r1_B_lite_evfirst (+ `hoch`) | 68.5 % | +4/−9 | 34 % | 71 % | 46 % | 1.42 | 639 |
| r1_B_lite_gate | 67.5 % | +8/−15 | 39 % | 42 % | 41 % | 1.80 | 720 |
| r1_B_lite_tb512 | 70.0 % | +4/−6 | 49 % | 30 % | 37 % | 2.86 | 789 |
| r1_B_pool_low (3.1, thinking low) | 81.3 % | +5/−7 vs pool base | 62 % | 47 % | 53 % | 2.14 | 1,936 + 222 |

Bootstrap on dev (F1 difference against lite25_v3): secq_m +6.3 (95 % interval +0.6 to +12.0); conf +6.0 (−3.0 to +14.6).

## Recommendation (the agent's)
- Send `r1_B_lite_secq_m` to test as the new 2.5-lite backup; `r1_B_lite_conf` as a second candidate.
- Keep 3.1 at thinking minimal.
- 2.5-lite does not follow rule text or self-checks. Its remaining false codes are guideline cases that it marks `hoch`.

Tools: `run_b.py` (`--sec-quote`, `--sec-floor`, `--gate`, `--pools`, `--evidence-first`; raw answers in `raw/`), `conf_sim.py`, `gate_sim.py`, `analyze.py`.

## Test (orchestrator, 2026-10-12)

| variant | golden | vs lite25_v3 | found | prec | F1 | codes | base $ |
|---|---|---|---|---|---|---|---|
| lite25_v3 | 63.4 % | — | 50 % | 35 % | 41 % | 2.38 | 637 |
| r1_B_lite_secq_m | 61.3 % | +4/−8 | 47 % | 39 % | 42 % | 2.05 | 673 |
| r1_B_lite_conf | 63.4 % | +0/−0 | 29 % | 78 % | 42 % | 1.32 | 637 |

From the secq_m raw log (`conf_sim.py --split test`): unfiltered F1 40.5 %, `>= mittel` 42.3 %, `hoch` only 42.8 %.

**The dev gain (+6 F1) did not hold on test: about +1 point, within the noise.** secq_m also lost 2 golden points.
