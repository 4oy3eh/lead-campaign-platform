# rounds/r3/F/ — fix the notes (3.1, base `o_snippool_notes`)

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `mdiff.py` | Multi dev: per-site code differences between variants (free) |
| `sim94.py` | Simulate dropping secondary 94 codes when the primary is 94 (free) (needs data or a key that is not shipped) |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `*.txt` (other than logs) — the prompt templates and prompt blocks the variants used

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
