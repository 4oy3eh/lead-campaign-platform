# rounds/r1/A/ — rules from errors

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `diff.py` | Secondary codes gained / lost by a variant against one or two base runs (multi dev) |
| `fpstats.py` | FP / miss statistics of multi dev runs, split by candidate place (pool 1 / pool 2) |
| `run_a.py` | run_pools.py with a stricter pool-2 header (r1-A) (needs data or a key that is not shipped) |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
