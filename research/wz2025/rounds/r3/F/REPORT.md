# r3 / F report: fix the notes (3.1, base `o_snippool_notes`)

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $2.08 of $3. Tools: `sim94.py`, `mdiff.py`.

## Variants
- **`notes_f.json`** (30 keys), C's notes with these changes:
  - 46/47 "auch Direktvertrieb ist 47", without the maker sentence;
  - 94.12 persons only;
  - 94.20 with Beamtenbünde and a seniors sentence;
  - E's 94.99 catalog fixes;
  - the Wohlfahrt clause narrowed to umbrellas of independent Träger;
  - 94.11 "not the members' trade";
  - 93.19.0 for sports federations.
- **`r3_F_notes`:** the prompt unchanged.
- **`r3_F_shop`:** A's goods bullet softened.
- **`r3_F_final`:** shop plus a club-umbrella rule.
- **"Drop secondary 94 codes when the primary is 94":** simulated free, no gain on either reference. Not run.

## Dev board

| variant | golden | found | prec | F1 | main | base $ |
|---|---|---|---|---|---|---|
| o_snippool_notes / _rep | 82.8 / 82.8 % | 64 % | 62 / 60 % | 63 / 62 % | 80 % | 1,642 + 222 |
| r3_F_notes / _rep | 82.8 / 81.8 % | 62 % | 61 / 57 % | 61 / 59 % | 82–83 % | 1,658 + 222 |
| r3_F_shop | – | 66 % | 62 % | 64 % | 79 % | 1,653 + 222 |
| r3_F_final / _rep | 81.8 / 81.8 % | 64 % | 62 / 58 % | 63 / 61 % | 80–81 % | 1,671 + 222 |

## Per-note flips (6 runs against 2 reference runs)
- **94.12 persons-only:** fixes firma-0036 (6/6) and firma-0575. It breaks firma-0432 in 3/6 through the word "Träger": keep the note, drop the word.
- **94.20 Beamtenbünde + seniors:** firma-0478 and firma-0416 fixed 6/6. Keep.
- **Narrowed Wohlfahrt clause:** safe but weak. Keep.
- **46/47 Direktvertrieb:** firma-0408 fixed 6/6, firma-0576 lost 2/4. About even.
- **Club-umbrella rule:** fixes firma-0392 and loses firma-0080. Drop.
- **Softened goods bullet:** brings back the salon's shop but also the dealer's financing and the agency's design (3/3). Drop.
- **Retrieval misses, out of the notes' reach:** firma-0498, firma-0266, firma-0211, the notary chamber (pool 2 only), dge, firma-0504, firma-0090, firma-0577.

## Recommendation (the agent's)
- No r3 variant beats `o_snippool_notes` by more than noise.
- For production, take the catalog-backed note fixes, with "Träger" removed from 94.12.

## Test (orchestrator)

`o_final` is `r3_F_notes` with "Träger" removed from the 94.12 note (`rounds/orch/notes_final.json`).

| variant | split | golden | found | prec | F1 | main | base $ |
|---|---|---|---|---|---|---|---|
| o_snippool_notes / _rep | dev | 82.8 / 82.8 % | 64 % | 62 / 60 % | 63 / 62 % | 80 % | 1,642 + 222 |
| o_final / _rep | dev | 82.3 / 82.8 % | 62 / 63 % | 60 / 62 % | 61 / 62 % | 81–82 % | 1,658 + 222 |
| o_snippool_notes / _rep | test | 74.2 / 74.2 % | 57 % | 55 / 56 % | 56 / 57 % | 77 % | 1,637 + 222 |
| o_final / _rep | test | 74.7 / 74.7 % | 59 / 54 % | 54 / 53 % | 57 / 53 % | 74–76 % | 1,648 + 222 |

**Equal within noise.** Round 3 brings no test gain, so the stop rule is met: two rounds running below noise.
