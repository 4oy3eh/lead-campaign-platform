# harness/ — the WZ lab: measure classifier variants the same way

The lab's shared library and command-line tools. Every agent and every round
measured through these, so their numbers are comparable. A variant is one
judge configuration (model, prompt template, candidate list, settings); its
answers land in `results/<variant>/<dataset>_<split>.jsonl`.

## Files

| file | what | runs offline |
|---|---|---|
| `lab.py` | Library: datasets (`load_items`, `golden_rows`, `multi_labels`), `Variant`, the budgeted Gemini runner `run()`, metrics (`metrics_golden`, `metrics_multi`, `paired_primary`, `offered`, `level_hits`) | metrics yes; `run()` no |
| `board.py` | The leaderboard: every variant with results on a split, paired sign test against a reference, `--levels` for L1–L5 | **yes** |
| `errors.py` | A variant's wrong main codes, false secondaries and missed activities, each with its place among the candidates (`#3`, `pool2`, `not offered`) | **yes** (`--text` prints nothing without the local texts) |
| `agreement.py` | Inter-annotator agreement of the multi set; writes the arbiters' worklists | **yes** |
| `make_consensus.py` | Merges agreed annotations and the arbiters' decisions into `data/multi/consensus.jsonl` | **yes** |
| `run.py` | Judge one variant on one dataset split | no: Gemini key + site texts |
| `run_pools.py` | `run.py` with two labelled candidate pools (main decision / further areas) | no: Gemini key + site texts |
| `build_data.py` | Built the frozen inputs once: documents, baseline candidates, splits | no: production crawl database |
| `expand_multi.py` | Added sites 121–240 (map data, association members) to the multi set | no: production crawl database |

## Data the lab reads

| path | what |
|---|---|
| `golden/golden.jsonl` | 397 scored golden sites: site URL, language, split, the adjudicated primary code (see `golden/README.md`) |
| `data/multi_sites.json` | the 240 multi-activity sites and their language |
| `data/multi/consensus.jsonl` | the multi labels: two independent annotations per site plus an arbiter |
| `data/multi/key.json` | site number → website (never shown to annotators) |
| `data/candidates/<name>_<dataset>.json` | candidate lists `{key: [[code, cosine], ...]}`, best first. `baseline_*` is the retrieval the app shipped first, 20 deep; a negative score marks a pool-2 code |
| `data/splits.json` | dev / test per document (md5 of the key). Agents tuned on **dev**; **test** was measured by the orchestrator only |
| `prompts/` | judge prompt templates: `v4.txt` is the one the app ships, `base.txt` the one before |
| `variants/*.json` | reference variant specs (see `lab.py: Variant`) |
| `results/<variant>/<dataset>_<split>.jsonl` | one line per judged document: key, model, outcome, codes, tokens, cost |
| `ledger.jsonl`, `budget.json` | every paid run and its cost; the lab refuses to pass `cap_usd` |

Not shipped: the site texts (`data/golden_docs.json`, `data/multi_docs.json`)
and the document vectors (`data/*_queries_001.npz`). They are git-ignored; with
local copies `run.py` judges again.

## Commands (from the repository root)

```bash
python research/wz2025/harness/board.py --split test --ref ref31_v4     # offline
python research/wz2025/harness/board.py --split test --levels --only ref31 lite25
python research/wz2025/harness/errors.py ref31_v4 multi dev --kind fp   # offline
python research/wz2025/harness/agreement.py                             # offline
# historical, needs the site texts and a Gemini key:
python research/wz2025/harness/run.py research/wz2025/variants/ref31_v4.json golden dev --agent NAME
python research/wz2025/retrieval/run_pools.py SPEC multi dev --agent NAME
```

A rerun of `run.py` answers only what is missing. Each process runs one
variant, because the schema and the code cap are installed process-wide.

## Metrics

- **levels:** `board.py --levels [--only NAME ...]` prints golden primary and
  multi main right at each WZ level: L1 Abschnitt, L2 Abteilung, L3 Gruppe,
  L4 Klasse, L5 Unterklasse. Report all five.
- **golden `primary`:** exact Unterklasse (L5) of the main activity. On dev,
  ±7 points at 95 %; compare variants **paired**. `board.py` prints the
  documents only one of the two got right and an exact sign test.
- **multi `found` (recall):** of the activities besides the main one, the
  share our codes contain.
- **multi `prec`:** of our secondary codes, the share in the annotation.
- **multi `F1`:** of the two above.
- **multi `xdiv`:** found among activities in another division than our
  primary code.
- **multi `main`:** main code exact.
- **cost:** `$/doc` is the interactive list price, `base $` the whole base
  (1.9M documents) at the batch list price. Both are computed from the
  tokens. The ledger's paid cost is lower on repeated runs because Gemini
  caches repeated prompt prefixes implicitly; production gets no such
  discount, so the board ignores it. Two-pool and merged-area variants also
  need an extraction call: add **$222 per base** to their `base $`.

**Objective for every proposal.** Keep the golden primary accuracy within
1 point of the reference (paired), then maximise the multi F1. A cost increase
must be stated per base.
