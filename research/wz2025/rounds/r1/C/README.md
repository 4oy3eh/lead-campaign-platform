# rounds/r1/C/ — examples and definitions

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `compare.py` | Compact per-site comparison of multi dev runs (free, reads results) |
| `run_c.py` | run_pools.py with short "Abgrenzung" notes attached to candidate entries (needs data or a key that is not shipped) |
| `run_c_orch.py` | run_pools.py with short "Abgrenzung" notes attached to candidate entries (needs data or a key that is not shipped) |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used
- `log_*.txt`, `err_*.txt` — run summaries and error listings as printed (no site text)

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
