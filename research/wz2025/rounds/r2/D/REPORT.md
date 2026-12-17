# r2 / D report: combine and cut cost (3.1)

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $3.14 of $5. Runner: `rounds/r1/C/run_c.py` unchanged, with `--notes rounds/r2/D/notes_trim.json` (plus `--single` for single lists).

## Variants
- **`notes_trim.json`:** C's notes with three changes:
  - the generic 46/47 prefix notes dropped, the maker sentence with them;
  - the Wohlfahrt clause dropped;
  - a 93.19.0 note on sports federations added.
- **`r2_D_trim`:** `r1_C_notes` with the trimmed notes (pool base).
- **`r2_D_cap4`:** the same with `max_secondary` 4.
- **`r2_D_snip`:** the single list `r_snip10` with A's bullets, the trimmed notes, and the three-question test applied to every secondary.
- **`r2_D_snipb`:** the single list with bullets and notes, without the test.
- **`r2_D_snip10ref_rep`:** a repeat of `ret31_snip10`. It is very stable: golden +1/−1, F1 48 / 47.

## Dev board

| variant | golden | found | prec | F1 | main | codes | base $ |
|---|---|---|---|---|---|---|---|
| r1_C_notes / _rep | 83.3 % | 61 / 60 % | 59 / 57 % | 60 / 58 % | 80 % | 1.86–1.90 | 1,653 + 222 |
| r2_D_trim / _rep | 83.3 / 82.3 % | 59 / 62 % | 54 / 58 % | 56 / 60 % | 79 % | 1.84–1.86 | 1,638 + 222 |
| r2_D_cap4 | – | 60 % | 47 % | 53 % | 80 % | 2.01 | 1,632 + 222 |
| ret31_snip10 / rep | 80.8 / 80.8 % | 52 % | 44 % | 48 / 47 % | 76–79 % | 2.08–2.11 | 1,320 |
| r2_D_snip / _rep | 81.8 / 81.3 % | 51 % | 53 / 50 % | 52 / 50 % | 80 % | 1.79–1.82 | 1,475 |
| r2_D_snipb / _rep | 80.8 / 81.8 % | 53 % | 51 / 50 % | 52 / 51 % | 78–79 % | 1.92–1.95 | 1,443 |

## Findings
- **The trim is neutral.** It fixes the over-fires (firma-0433, firma-0147, firma-0408, firma-0150) and loses about as many: firma-0432 (the Wohlfahrt clause had fixed it), firma-0576, and firma-0301 / firma-0118 (the "sale to private customers is retail" hint).
- **cap 4 fails.** It adds 15 false codes for 1 right one: a fourth slot gets filled, and the dealer's financing comes back.
- **On the single list, rules and notes give +3.5 F1 on dev** against a very stable reference, but stay about 7 F1 below the pool recipe. Its gap is retrieval: side activities are not in the single top 10.
- **The three-question test on all secondaries is at F1's break-even** (snip ≈ snipb).
- **Made worse:**
  - firma-0387 loses the salon's real shop 47.75.0 (the bullet on goods sold with the own service over-reaches);
  - firma-0575 drifts 94.11 → 94.12 (the 94.12 note's "Fachleute").

## Recommendation (the agent's)
- **Cheap option:** `r2_D_snipb`, about $1,445 per base, no extraction call.
- **Quality option:** keep `r1_C_notes`.
- **Not:** `max_secondary` 4.
- **Next:**
  - fix the notes rather than drop them: put back a 46/47 note "Verkauf an Privatkunden, auch Direktvertrieb, ist 47" without the maker sentence; narrow the Wohlfahrt clause to an umbrella without own services; 94.12 members are persons, not institutions;
  - soften the bullet on goods sold with the own service;
  - single-list recall is a retrieval question.

## Test (orchestrator)

| variant | golden | vs ret31_snip10 | found | prec | F1 | main | base $ |
|---|---|---|---|---|---|---|---|
| ret31_snip10 | 74.2 % | — | 55 % | 46 % | 50 % | 78 % | 1,319 |
| r2_D_snipb / _rep | **74.7 / 75.3 %** | +5/−4, +7/−5 | 52 / 53 % | 46 / 49 % | 49 / 51 % | 76 % | 1,446 |
| r1_C_notes / _rep | 72.7 % | +7/−10 | 58 / 62 % | 58 % | 58 / 60 % | 76 / 73 % | 1,647 + 222 |
| ref31_v4 | 70.1 % | | 57 % | 48 % | 52 % | 73 % | 1,353 |

**On test, rules and notes on the single list do not raise F1** (49 / 51 against 50). The golden gain over snip10 is within the noise. The multi gain needs the pool base and the rules together.
