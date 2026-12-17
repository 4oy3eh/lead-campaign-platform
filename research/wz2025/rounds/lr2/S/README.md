# rounds/lr2/S/ — secondaries (F1) for 2.5-flash-lite on top of `lr1_Q_k1m`

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `dump.py` | Print every multi dev site's answer from a raw log: gold, primary, secondaries (needs data or a key that is not shipped) |
| `feat.py` | Free analysis: precision of lite's secondaries by feature, from raw logs (needs data or a key that is not shipped) |
| `run_s.py` | Role S's runner (lr2): Q's schema plus a free-text offers list, raw logging, filters (needs data or a key that is not shipped) |
| `sim_rules.py` | Free: guideline-based secondary filters keyed on the primary, on stored results |
| `sim_s.py` | Free post-processing simulations of lite's secondaries on raw logs (needs data or a key that is not shipped) |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used
- `log_*.txt`, `err_*.txt` — run summaries and error listings as printed (no site text)

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
