# tools/ — the adjudicated golden and the judge-arm scores

Offline: both read only shipped files and the app's catalog
(`shared/wz_taxonomy.py`).

| file | what |
|---|---|
| `golden.py` | Builds `golden/golden.jsonl` from the label pack: who decides a dispute, what enters the strict and the permissive reference set, what is excluded and why. `build_golden()`, `render_golden()`, `write_golden()`, `is_current()`, `summarize()`; `--check` fails on a stale file |
| `compare.py` | Scores a judge run (`runs/*.jsonl`) against the golden: accuracy at the five WZ levels with bootstrap intervals, retriever recall, where the errors come from, the whole code set, each reader against the golden. `load_cases()`, `load_golden()`, `level_accuracy()`, `retrieval_recall()`, `error_split()`, `set_metrics()`, `format_golden_report()` |

```bash
python research/wz2025/tools/golden.py --check
python research/wz2025/tools/compare.py --report research/wz2025/runs/wz_pilot_400_31lite.jsonl
```

`compare.py` defaults to the pilot run and the shipped golden. `--votes
--labels DIR` scores against a vote among annotator files instead; the
reasons not to do that on this pack are in `../METHODOLOGY.md`.

Both came from the app's research branch (`enrichment/wz_classifier/`), where
they imported the research-only pilot pipeline; here they carry their own
paths. Tests: `../tests/test_golden.py`.
