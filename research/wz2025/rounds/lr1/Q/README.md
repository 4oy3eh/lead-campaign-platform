# rounds/lr1/Q/ — a prompt written for a small model (2.5-flash-lite)

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `anal.py` | Free analysis of a variant's golden/multi main-code errors by WZ section |
| `l1list.py` | List L1 (section) errors of a variant on dev, with gold rank among candidates |
| `mdiff.py` | Multi dev main-code flips of two variants (free, reads results) |
| `post.py` | Free post-processing simulations on Q's raw multi logs (needs data or a key that is not shipped) |
| `run_q.py` | Role Q's runner: lab.run with Q's answer schema, raw logging, optional floor (needs data or a key that is not shipped) |
| `sim.py` | Score secondary-confidence floors offline from this folder's raw logs (free) (needs data or a key that is not shipped) |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used
- `log_*.txt`, `err_*.txt` — run summaries and error listings as printed (no site text)

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
