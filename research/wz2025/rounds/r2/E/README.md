# rounds/r2/E/ — 2.5-lite, last try

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `gdiff.py` | Golden dev per-document primary diff of two variants (free, reads results) |
| `run_e.py` | Role E's runner: single list + C's candidate notes + B's quote / floor (needs data or a key that is not shipped) |
| `run_e_orch.py` | Role E's runner: single list + C's candidate notes + B's quote / floor (needs data or a key that is not shipped) |
| `sim.py` | Score secondary-confidence floors offline from this folder's raw logs (free) (needs data or a key that is not shipped) |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
