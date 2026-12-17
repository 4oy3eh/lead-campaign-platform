# lr1 / P report: main code and the hierarchy (2.5-flash-lite)

*(Returned by the agent as its final message; saved and condensed by the orchestrator. Full log: `NOTES.md`.)*

Dev only; spent $1.07 of $3.

## Analysis
- **Lite's L1 gap to 3.1 is mostly Abschnitt T (94 associations):** golden T at L1, lite 41/53 against 52/53 for 3.1.
- **The members' trade wins at rank 1** although the gold 94 code is among the candidates in 19 of 26 cases.
- **Shop against maker:** 5 cases.
- **L2 errors with L1 right are rare,** so the loss happens at L1.

## Variants
- A field `abschnitt` before the code (enum = the sections among the candidates), candidates tagged `[Abschnitt X]`, a short T / G rule.
- Variants:
  - `sec`: the field after the areas;
  - `org`: plus an organisation-kind field;
  - `first`: the field before the areas;
  - `grp`: candidates grouped by section;
  - **`r94`, a router:** only documents with a 94.x candidate get `sec`'s prompt; the rest keep V3, so their answers stay identical at temperature 0. One call per document, decided from the candidates.

## Dev

| variant | golden L1 | L2 | L3 | L4 | L5 | vs ref | multi main L5 | F1 | base $ |
|---|---|---|---|---|---|---|---|---|---|
| ret25_snip10 | 87.2 | 85.2 | 79.8 | 76.4 | 74.4 | — | 64.1 | 35 | 622 |
| lr1_P_sec | 91.1 | 89.2 | 82.3 | 78.8 | 75.9 | +13/−10 | 64.1 | 37 | 660 |
| lr1_P_org | 88.2 | 86.2 | 79.8 | 76.4 | 72.9 | +9/−12 | 66.0 | 35 | 676 |
| lr1_P_first | 87.2 | 85.7 | 79.8 | 76.8 | 73.9 | +9/−10 | 62.1 | 33 | 650 |
| lr1_P_grp | 88.7 | 86.2 | 78.8 | 75.4 | 73.4 | +8/−10 | 65.0 | 36 | 660 |
| **lr1_P_r94** | 91.1 | 89.2 | 83.3 | 79.8 | 77.3 | +6/−0* | 68.0 | 36 | 634 |

**Findings:**
- **Full-prompt edits gain on 94 documents and lose 1–5 elsewhere:** jitter, and trades moving F → C. The router avoids this.
- **Kreishandwerkerschaft and the Prüfingenieure are still wrong:** V3's areas name the members' trade, and the code follows the areas.
- **New error:** a sports federation 93.19 → 94.11.

## Test (orchestrator; `run_p_orch.py`)

| variant | golden L1 | L2 | L3 | L4 | L5 | vs ref | multi main L1 | L5 | F1 | base $ |
|---|---|---|---|---|---|---|---|---|---|---|
| ret25_snip10 | 80.4 | 78.9 | 73.2 | 68.6 | 64.9 | — | 76.6 | 60.9 | 39 | 631 |
| lr1_P_r94 | 83.5 | 82.0 | 75.8 | 71.6 | 66.5 | +5/−2 | 82.0 | 67.2 | 37 | 641 |

**The L1 gain held (+3.1); L5 shrank to +1.6, as the agent expected.** Q's prompt alone does as well, more cheaply.
