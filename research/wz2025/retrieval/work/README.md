# retrieval/work/ — the retrieval experiments

One script per lever the retrieval agent tried; the results are in
`../NOTES.md` and `../REPORT.md`. Run them from `research/wz2025/retrieval/`.

| file | lever |
|---|---|
| `analyze_ranks.py` | Where the gold codes rank in plain cosine order |
| `exp_divers.py` | Division-diverse lists, caps per division, hybrid BM25 (did not help) |
| `exp_snippets.py` | Synthetic website snippets as extra code-side vectors (the lever that shipped) |
| `exp_areas.py` | Per-activity retrieval from the extracted business areas (pool 2) |
| `exp_extractor.py` | A stronger extractor / HyDE upper bound (did not pay) |
| `final_tables.py` | The free recall tables of the report |
| `show_missed.py` | Further activities the top 10 misses |

All of them are historical: they need the document vectors and, for some, the
site texts or a Gemini key (see each module docstring).
