"""Discovery — AI market research: find suppliers of a product on the open web.

Qt-free building blocks only; the QThread that drives them lives in
``workers/discovery_worker.py``.

Modules:
    llm_client:       Provider-agnostic candidate search (Gemini + Google Search).
    candidate_filter: Domain normalisation, denylist, dedup, HTTP liveness.
"""
