# rounds/r1/B/ — structure and settings, and 2.5-lite's ceiling

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `analyze.py` | Free analysis of existing multi results: where do the false secondaries sit? |
| `conf_sim.py` | Score a secondary self-confidence filter offline from logged raw answers (needs data or a key that is not shipped) |
| `gate_sim.py` | Score other gate policies offline from the raw answers of a gated run (needs data or a key that is not shipped) |
| `run_b.py` | Role B's runner: lab.run plus an optional gated answer format and raw logs (needs data or a key that is not shipped) |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used
- `log_*.txt`, `err_*.txt` — run summaries and error listings as printed (no site text)

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
