# rounds/lr2/R/ — main code on top of Q (2.5-flash-lite)

One role of one prompt round: `REPORT.md` is the result, `NOTES.md` the
running log (see `../../README.md` for the protocol).

| script | what |
|---|---|
| `clusters.py` | Free analysis: router conditions on r_snip10 top 10 and main-code accuracy |
| `err.py` | Free analysis: main-code errors of a variant on dev, with the paraphrase and (needs data or a key that is not shipped) |
| `fieldpost.py` | Free: the routed fields' answers against the primary code, and a (needs data or a key that is not shipped) |
| `flips.py` | Free: per-document main-code flips of a variant against a base (dev), with |
| `run_r.py` | Role R's runner (lr2): Q's prompt and schema plus routed hint blocks and (needs data or a key that is not shipped) |
| `secdiff.py` | Free: multi dev secondary-code differences of a variant against a base |
| `sim.py` | Free simulation of a router: documents meeting COND take VARIANT's stored |

Other files:
- `*.json` — variant specs (`results/<name>/` holds their answers) and note dictionaries
- `log_*.txt`, `err_*.txt` — run summaries and error listings as printed (no site text)

Raw model answers (`raw/`) are not shipped: they quote the sites. Scripts
that read them, and the runners that call the Gemini API, are historical.
