# rounds/lr1/P/ — main code and the hierarchy (2.5-flash-lite)

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `bysec.py` | Free: L1 and L5 hits per gold Abschnitt for several variants (golden + multi main, dev) |
| `confuse.py` | Free analysis: where a variant's main code leaves the gold Abschnitt / Abteilung |
| `flips.py` | Free: per-document main-code flips of A against B (golden primary, multi main), dev (needs data or a key that is not shipped) |
| `lsign.py` | Free: paired sign test per WZ level (golden primary and multi main), A against B, dev |
| `run_p.py` | Role P's runner: lab.run plus domain-first answer fields and grouped candidates (needs data or a key that is not shipped) |
| `run_p_orch.py` | Role P's runner: lab.run plus domain-first answer fields and grouped candidates (needs data or a key that is not shipped) |
| `sim_router.py` | Free simulation: route by candidate set, then score like board.py |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used
- `log_*.txt`, `err_*.txt` — run summaries and error listings as printed (no site text)

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
