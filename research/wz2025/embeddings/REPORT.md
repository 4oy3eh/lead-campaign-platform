# Report: local embedding models vs gemini-embedding-001 (2026-10-18)

**Question.** Retrieval decides which 10 codes the judge may choose from, so
it caps accuracy. Would an open embedding model, run locally, offer the gold
code as often as the production embedder, at no per-document cost?

**Setup.** The same texts and the same scoring as production: each code is
scored 0.5 × cosine to its official description + 0.5 × the best cosine over
its four synthetic snippets. Measured on the 397 golden sites: is the gold
primary code among the top k candidates (g@k)? "all" = dev + test.

| model | g@5 all | g@10 all | g@10 test | g@15 all | docs/s |
|---|---|---|---|---|---|
| **gemini-embedding-001, 1536 (production)** | 84.9 % | **92.9 %** | 91.2 % | 96.0 % | API |
| gemini-embedding-001, 3072 | 84.6 % | 92.7 % | 91.2 % | 95.7 % | API ($0.26) |
| Qwen3-Embedding-4B, 4-bit, 2048 tokens, German instruction | 70.3 % | 85.1 % | 83.0 % | 87.9 % | 0.46 (thermal pauses) |
| Qwen3-Embedding-0.6B, fp16, 4096 tokens | 64.2 % | 74.6 % | 71.1 % | 79.8 % | 1.14 |

Throughput is on a laptop GPU (RTX 4060).

## Findings

- **The production embedder stays.** The best local model is 8 points behind
  at top 10, the small one 18.
- 3,072 dimensions are no better than the 1,536 production uses.
- Fusing Gemini and Qwen-4B scores: dev up, test down. No gain.
- The snippet weight 0.5 is best for every model.
- A German instruction adds about 3 points for Qwen-0.6B (77.6 % g@10 all).
- Cleaned site documents (menus, Impressum and JSON-LD dropped,
  `clean_docs.py`) change nothing for Qwen or Gemini ($0.09).
- **The cheap lever left is k:** top 15 offers the gold code on 96.0 % of
  sites (test 94.8 %) against 92.9 % at top 10, for about 1,100 more judge
  tokens per site. Not measured end to end.
- Untested: Qwen-4B/8B unquantised (through an API), OpenAI
  text-embedding-3-large, Voyage, Cohere, fine-tuning an open model on WZ data.

## Environment

The local runs used a separate virtual environment (`.venv_emb`, not
shipped, 4.9 GB) with these packages; they are listed here instead of pinned
in `../requirements.txt` because they are heavy and GPU-specific:

| package | version |
|---|---|
| torch | 2.11.0 (CUDA 12.8 build) |
| transformers | 5.20.1 |
| sentence-transformers | 6.1.0 |
| bitsandbytes | 0.50.2 (4-bit loading) |
| accelerate | 1.15.0 |
| numpy | 2.4.6 |

## Rebuilding

None of the inputs or vectors ship: `inputs.json` and `docs_clean.json` hold
the site texts, and the vector files (`baseline_gemini.npz`,
`vectors_*.npz`, `docs_*.npy`; 140 MB) are regenerable. With local copies of
the site texts (`data/golden_docs.json`, `data/multi_docs.json`) and the
document vectors:

```bash
python research/wz2025/embeddings/dump_inputs.py          # inputs.json + baseline_gemini.npz
cd research/wz2025/embeddings
.venv_emb/Scripts/python embed_local.py --baseline         # the Gemini row
.venv_emb/Scripts/python embed_local.py --model Qwen/Qwen3-Embedding-0.6B --tag q06
python gemini_full_dim.py                                  # the 3072 row (paid, ~$0.26)
```
