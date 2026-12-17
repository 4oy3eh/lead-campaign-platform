# retrieval/ — better candidate lists for the WZ judge

> **About `NOTES.md`.** It is the retrieval agent's working log, kept as
> written (apart from removed local paths and session notes) as a record of
> the process: hypotheses, dead ends and costs as they happened. The
> condensed result is `REPORT.md`, summarised in `../KNOWLEDGE.md`.

The retrieval agent's folder (step 2 of the lab, 2026-10-12): which candidate
codes the judge sees. `BRIEF.md` is the task it got, `NOTES.md` its running
log, `REPORT.md` the result (summarised in `../KNOWLEDGE.md`, "Retrieval").

| file | what |
|---|---|
| `rlib.py` | Shared helpers: the shipped index, document vectors, free recall of in-memory candidate lists (`recall`, `recall_line`), cached embedding, one structured Gemini call (`llm_json`) |
| `cands.py` | Builds the candidate files of the end-to-end runs (`data/candidates/r_*`) |
| `embed_multi.py` | Embedded the multi documents once (`data/multi_queries_001.npz`) |
| `extract.py` | The cheap LLM pass that lists a site's business areas |
| `gen_snippets.py` | Generated the four synthetic website snippets per code (now `data/wz2025/wz_snippets.jsonl` in the app) |
| `run_pools.py` | `harness/run.py` with two labelled candidate pools |
| `run_many.sh` | Runs several variant specs on golden dev and multi dev |
| `variants/` | The variant specs the agent measured |
| `work/` | The individual experiments (see `work/README.md`) |

Everything here is historical: it needs the document vectors, the site texts
or a Gemini key, none of which ship. Their outputs that the reports rest on do
ship: `data/candidates/` and the variants' `results/`.

Not shipped, and how to rebuild them (all need the site texts and a Gemini
key; cents each):
- the embedding caches `work/emb_RETRIEVAL_*.pkl`: any script that calls
  `rlib.embed_cached` refills them;
- the snippet matrix `work/snip_matrix.npz`: `work/exp_snippets.py`;
- the extracted areas `work/areas_*.jsonl`: `extract.py`;
- the snippets `work/snippets_*.jsonl`: `gen_snippets.py` (the app ships the
  frozen copy as `data/wz2025/wz_snippets.jsonl`);
- the run logs `*.log` (git-ignored everywhere in the repository): the
  numbers they held are in `NOTES.md` and `REPORT.md`.

**Not shipped, in one line:** `work/emb_RETRIEVAL_*.pkl`, `work/snip_matrix.npz`, `work/snippets_*.jsonl` (regenerable caches, 85 MB), `work/areas_*.jsonl` (model output about the sites, regenerable) and the run logs (git-ignored). See [`../README.md`, "Historical only"](../README.md#historical-only-needs-data-or-keys-that-are-not-shipped).
