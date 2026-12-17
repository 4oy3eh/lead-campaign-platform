# Brief: better candidate lists (retrieval) for the WZ judge

You improve **which candidate codes the judge sees**, for both judges:
gemini-3.1-flash-lite (reference) and gemini-2.5-flash-lite (cheap backup).
Read `../harness/README.md` and `../KNOWLEDGE.md` first: they hold the system, the
measured facts and the metrics. Work only on the **dev** split.

## The goal, in numbers

- **Reference on dev** (multi labels = `data/multi/consensus.jsonl`, double
  annotation plus arbiter; sites 181–240 are still being labelled and join
  automatically: the board scores stored answers against the current
  labels, so re-run the board at the end, not the judge):

  | judge | golden primary | multi found | multi precision | multi F1 | multi main |
  |---|---|---|---|---|---|
  | 3.1 (`ref31_v4`) | 78.8 % | 62 % | 54 % | 58 % | 75 % |
  | 2.5-lite (`lite25_v3`) | 70.9 % | 54 % | 35 % | 42 % | 60 % |

- **Retrieval on dev, baseline** (`lab.offered`):

  | k | golden reference offered | multi main | multi other activities | other division |
  |---|---|---|---|---|
  | 10 | 88 % | 93 % | 74 % | 68 % |
  | 15 | 93 % | 96 % | 80 % | 74 % |
  | 20 | 94 % | 96 % | 83 % | 78 % |

- **Objective:**
  - per judge, keep the golden primary within 1 point of the baseline
    (paired);
  - raise the multi F1;
  - above all, get the other activities offered without diluting the
    primary decision.

## Tools (research/wz2025/harness/lab.py)

- **Data:**
  - `lab.load_items(dataset, "dev")`: documents and gold codes;
  - `lab.load_candidates(name, dataset)`: candidate files in
    `data/candidates/<name>_<dataset>.json`, `{key: [[code, score], ...]}`,
    best first;
  - `data/golden_queries_001.npz`: the golden documents' production
    vectors, in `golden_docs.json` order.
- **Measuring:**
  - `lab.offered(name, dataset, "dev", k)`: free recall of a candidates
    file;
  - end to end: write a variant JSON with `"candidates": "<your name>"`,
    run `python research/wz2025/harness/run.py <variant> golden dev --agent retrieval`
    (and `multi dev`), then `python research/wz2025/harness/board.py --split dev`.
  - Use the reference variants' prompt and schema:
    `variants/ref31_v4.json` and `variants/lite25_v3.json`; change only the
    candidates (and `top_k` / `detailed` if that is the lever).
- **Production pieces to reuse, not reimplement:**
  - `enrichment.wz_classifier.batch.load_resources()`: index and embedding
    config;
  - `index.load_index().search(vector, k)`;
  - `embeddings.GeminiEmbedder`: the production document embedding is
    `embed_queries([assembled_text])`, task type RETRIEVAL_QUERY;
  - `descriptions.build_all()`: the code-side texts the index embeds;
  - `lexical.default_lexical_index().rank(text, depth)`: BM25 over character
    5-grams;
  - `retrieval.fuse` / `CandidateConfig`: hybrid RRF.
- **Multi set vectors:** embed `data/multi_docs.json` once with the
  production embedder and save `data/multi_queries_001.npz` (keys and
  vectors, in that file's order) for everyone.

## Levers, in order of expected gain per dollar

Measure free recall first, then end to end for the 2–3 best.

1. **A diverse list.** The top N by cosine plus the best codes of other
   divisions. Or a separate, labelled pool of candidates for further
   activities, if the judge prompt can show two pools: write the prompt
   variant too.
2. **Code-side texts.** 3–5 synthetic "typical German company website"
   snippets per Unterklasse, generated once by an LLM (983 codes; state the
   cost). Embed them as RETRIEVAL_DOCUMENT; score a code by the maximum over
   its vectors (or mixed with the official vector). Check 94.x
   (associations) and the retail / repair / manufacturing neighbours
   especially.
3. **A second pass for uncovered activities.** From the judge's answer, or
   a cheap extraction call, take the activities no candidate covers, embed
   them and retrieve again. State the extra cost per document.
4. **Hybrid and k per judge.** The weak judge (2.5-lite) gets worse with 20
   candidates; the strong one may not.
5. **HyDE as an upper bound only.** Rewrite each site into WZ-style activity
   statements with a cheap LLM and embed them. Report gain against cost.

## Rules

- **Budget:** $15 of the lab's cap for all your Gemini spending.
  - Judge runs: `run.py` records them.
  - Embeddings and LLM generation you call yourself: add one ledger line
    each with `lab.record({"agent": "retrieval", "variant": "<what>",
    "dataset": "-", "split": "dev", "documents": N, "usd": cost})`.
  - Check `lab.spent_usd()`.
- Use `--workers` ≤ 4; rate limits are shared with other agents.
- **dev only.** Never run the test split.
- **No changes outside** `research/wz2025/retrieval/` and `research/wz2025/data/candidates/`
  (and the shared `multi_queries_001.npz`).
- Read the database only: no writes.
- The repository is not yours to change: propose the production change in
  the report.

## Deliverable: `research/wz2025/retrieval/REPORT.md`

1. Free recall@k (dev) of every configuration you tried.
2. End-to-end dev results, both judges, against the baseline:
   - golden primary, paired +/−;
   - multi found / precision / F1 / other-division;
   - cost per document and for the whole base (1.9M documents, batch
     price).
3. **Recommendation per judge:**
   - the configuration;
   - its one-off and per-document cost;
   - which production modules change and how (a sketch, not code);
   - the risks.
4. What did not work, briefly. It goes into `KNOWLEDGE.md`.
