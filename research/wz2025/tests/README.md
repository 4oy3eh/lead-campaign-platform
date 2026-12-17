# tests/ — offline tests of the WZ research

Run by `mise run test` together with the app's suite, and in CI with
`LCP_TEST_STRICT=1` (any skip fails; `conftest.py` re-registers the app
suite's strict-mode hooks for this folder). No database, no API key, no
network.

| file | what |
|---|---|
| `conftest.py` | Puts `tools/`, `harness/` and the repository root on `sys.path`; strict mode |
| `test_golden.py` | How `tools/golden.py` decides the reference (agreement, 2-of-3, operator, exclusions, refused inputs) and how `tools/compare.py` scores against it; the committed `golden/golden.jsonl` is a byte-for-byte fresh build of the committed labels |
| `test_offline.py` | The label files load (397 golden, 240 multi sites); `harness/board.py` reproduces the README's test-split numbers from the shipped `results/` with every proxy pointed at a closed port; a judge arm scores against the golden; no label, run or annotation file carries site text or an e-mail address |
| `test_privacy.py` | Every tracked text file under `research/wz2025/`: no phone number, no e-mail address, no "Impressum" / "Geschäftsführer" / "Inhaber" outside a short allowlist of prose files (never in a `.jsonl` row), and no string over 300 characters in a `.jsonl` row. A second test plants one example of each and checks it is caught |

```bash
python -m pytest research/wz2025/tests -q
```
