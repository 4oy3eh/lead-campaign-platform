# embeddings/ — local embedding models against the production embedder

Could an open embedding model running locally replace gemini-embedding-001
for retrieval? (2026-10-18.) The answer and the table are in `REPORT.md`.

| file | what |
|---|---|
| `dump_inputs.py` | Dumps the texts both sides embed (`inputs.json`) and the Gemini baseline vectors (`baseline_gemini.npz`) |
| `embed_local.py` | Embeds codes and sites with a local model (Qwen3-Embedding) on the GPU and scores recall like production |
| `exp_docs.py` | Re-embeds only the site documents (raw or cleaned) against a run's code vectors |
| `clean_docs.py` | Drops navigation fragments, the Impressum and JSON-LD from a site document |
| `gemini_clean_docs.py` | The cleaned documents through the production Gemini embedder |
| `gemini_full_dim.py` | Gemini at 3,072 dimensions instead of 1,536 |

All historical: they need the site texts and write vector files, none of which
ship (see `REPORT.md`, "Rebuilding").

**Not shipped:** `inputs.json` and `docs_clean.json` (site text: privacy), `baseline_gemini.npz`, `vectors_*.npz` and `docs_*.npy` (140 MB, regenerable) and the `.venv_emb/` environment (4.9 GB). See [`../README.md`, "Historical only"](../README.md#historical-only-needs-data-or-keys-that-are-not-shipped).
