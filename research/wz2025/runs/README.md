# runs/ — the judge-arm replays on the 400-document pilot

Retrieval held fixed (gemini-embedding-001, top 10 over the first shipped
index), the pilot prompt (`prompts/wz_classify_pilot.txt`), one judge per
file. Scored by `tools/compare.py` against `golden/golden.jsonl`.

| file | judge | settings |
|---|---|---|
| `wz_pilot_400.jsonl` | gemini-2.5-flash-lite | the original pilot run, temperature 0 |
| `wz_pilot_400_replay_lite.jsonl` | gemini-2.5-flash-lite | the replay check: same model and settings, same answers |
| `wz_pilot_400_flash.jsonl` | gemini-2.5-flash | default thinking, 4,096 output tokens (329 of 400 documents; 32 answers cut off) |
| `wz_pilot_400_flash_nothink.jsonl` | gemini-2.5-flash | thinking budget 0, temperature 0 |
| `wz_pilot_400_31lite.jsonl` | gemini-3.1-flash-lite | thinking level minimal, temperature 1 |
| `wz_pilot_400_35lite.jsonl` | gemini-3.5-flash-lite | thinking level minimal, temperature 1 |

Line 1 is `_meta` (model, settings, tokens, cost); then one row per document:
id, stratum, weight, language, length, candidates with scores, the verdict
(codes, confidence, retriever rank) and token usage.

**Removed on import:** the verdict's `evidence` (a verbatim quote from the
site) and `reasoning` (the model's paraphrase of it), because they carry
scraped site text. Nothing `compare.py` scores was removed. One connection
error message was translated from a Russian Windows locale.
