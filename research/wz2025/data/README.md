# data/ — the lab's frozen inputs (text-free)

| path | what |
|---|---|
| `splits.json` | dev / test per document of both sets (md5 of the key) |
| `multi_sites.json` | the 240 multi-activity sites (`key` = website) and their language |
| `candidates/` | the candidate lists every variant judged: `{key: [[code, score], ...]}`, best first; a negative score marks a pool-2 code. Kept because some came from paid extraction calls |
| `multi/` | the multi-activity annotation: guideline, prompts, both annotation rounds, the arbiters' decisions, `consensus.jsonl`, `key.json` (site number → website) and `catalog_titles.tsv` |

The annotation files keep the codes, the activity names and the
confidence; the verbatim site quotes (`evidence`) and the free-text notes were
removed on import, because they quote scraped site text. The same consensus
with quotes is kept privately, outside the repository; the app's
`data/wz2025/eval/multi_activity.jsonl` is now a synthetic stand-in.

Not shipped (git-ignored here): the site texts `golden_docs.json` and
`multi_docs.json`, the blind site files `multi/blind/`, the document vectors
`*_queries_001.npz` and `multi/catalog.tsv` (derived from the app's
`data/wz2025/catalog.json`). See `../README.md` for how each is rebuilt.

**Not shipped, in one line:** `golden_docs.json`, `multi_docs.json`, `multi/blind/` (site text: privacy), `*_queries_001.npz` (vectors: regenerable) and `multi/catalog.tsv` (derived from the catalog). `multi/key.json` (site number → website) is shipped. See [`../README.md`, "Historical only"](../README.md#historical-only-needs-data-or-keys-that-are-not-shipped).
