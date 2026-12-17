"""WZ 2025 site classifier — embedding retriever plus LLM judge (pilot).

Pipeline: a compact site document (``enrichment.site_extractor``) is embedded
and matched against an index of curated WZ 2025 code descriptions; the top
candidates go to an LLM judge that picks the code. The taxonomy itself lives
in :mod:`shared.wz_taxonomy`.

Modules:
    descriptions: Curated embedding text per WZ 2025 code (pure, offline).
    embeddings: The one-model Gemini embedding seam.
    index: The catalog index and cosine top-K retrieval.
    judge: Prompt, response schema, verdict parsing and confidence.
    probe: Retrieval recall on hand-written probes (live).
    scope: Named company scopes a run may classify.
    batch: The batch runner and its CLI (``python -m ...batch``).
    batch_jobs: Judging through the Gemini Batch API.
    report: Run summaries, CSV, comparisons, one website's verdicts.
    export: One run as a SQL script for another database.
"""
