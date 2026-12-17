# enrichment/wz_classifier/ — WZ 2025 site classifier

Assigns official **WZ 2025** industry codes to a company from its website.

```
site_crawl_cache            shared.wz_taxonomy
  CompactSiteDoc              983 Unterklassen
        │                           │
        │                     descriptions.py  curated text per code
        │                           │
        │                     embeddings.py    ── ONE model ──┐
        │                           │                         │
        └──── embeddings.py ────────┼─────────────────────────┘
              (same model)          ▼
                              index.py  cosine top-K → candidates
                                        │
                                        ▼
                                  judge.py  decide + confidence
```

The retriever replaces a recursive walk down the five levels: one embedding
comparison against 983 leaf vectors costs a fraction of a cent and returns the
handful of candidates a judge can actually reason about.

**This folder carries the runtime only.** The research that measured it —
the adjudicated golden set, the judge-model runs, the lab's variants and
results, and the tools that score them — is in
[`research/wz2025/`](../../research/wz2025/README.md). The numbers quoted
below were measured there; the offline commands that reproduce them are in
its README.

## Files

| File | Class / Function | Purpose |
|------|-----------------|---------|
| `descriptions.py` | `DescriptionConfig`, `build_document()`, `build_all()` | Curated embedding text per WZ code: title, ancestor breadcrumb, official Erläuterung, official Stichwörter. Pure and offline |
| `embeddings.py` | `EmbeddingConfig`, `EmbeddingUsage`, `GeminiEmbedder`, `resolve_api_key()`, `price_per_1m_tokens()`, `with_dimensionality()` | The Gemini embedding seam. Fixes model, dimensionality and task types into one `space_key()`; L2-normalises every vector; counts characters, overflow and cost. `GeminiEmbedder(client=...)` sends through an existing client (the batch shares one; tests pass a fake); `embed_queries(texts, client=...)` sends one call through another entry's client. API errors propagate unretried (the WZ run retries them in the LLM client's engine) |
| `index.py` | `WZIndex`, `Candidate`, `build_index()`, `load_index()`, `save_index()`, `load_snippet_texts()`, `embed_snippets()` | Builds and searches `data/wz2025/wz_index.npz`. Top-K over a 983×1536 matrix; with the shipped snippets a code scores 0.5 × official cosine + 0.5 × its best snippet cosine |
| `lexical.py` | `LexicalIndex`, `tokenize()`, `default_lexical_index()`, `LEXICAL_VERSION` | BM25 over character 5-grams of the same code descriptions the index embeds. In memory, built in about a second, no API. See [Hybrid retrieval](#hybrid-retrieval) |
| `contacts.py` | `contacts_schema()`, `build_contacts_prompt()`, `parse_contacts()`, `impressum_sha256()`, `apply_run_contacts()`, `DEFAULT_CONTACTS_MODEL` | The contacts domain: prompt, response schema, parsing, and writing a run's contacts into `companies` through the enrichment's own rules. See [Contacts from the Impressum](#contacts-from-the-impressum) |
| `contacts_stage.py` | `ContactsSettings`, `ContactsSource`, `InteractiveContacts`, `read_contacts_reply()`, `ContactsSummary` | The contacts stage of a run: what to ask, which sites still need it, and the interactive pool |
| `contacts_batch.py` | `submit_contacts()`, `settle_contacts_job()`, `collect_contacts()`, `contacts_until_done()` | The contacts stage through the Gemini Batch API, in jobs of its own on the WZ jobs' machinery |
| `retrieval.py` | `CandidateConfig`, `fuse()`, `HYBRID_VECTOR_DEPTH` | How a run ranks its candidates (`vector` or `hybrid` rank fusion) and how many it shows in full. Part of the run identity; the default adds nothing to a run's key |
| `judge.py` | `Verdict`, `SecondaryCode`, `response_schema(candidates, shape)`, `SCHEMA_SHAPES`, `build_prompt()`, `normalize_document()`, `format_candidates()`, `parse_verdict()`, `combined_confidence()`, `NO_CODE` | Decides between the candidates. Constrained-decoding schema over the candidate codes, German prompt in `prompts/wz_classify.txt`, multi-label (1 primary + up to 3 secondary: every business area the site explicitly offers gets a code, see `data/wz2025/eval/README.md`), confidence combined from signals rather than self-reported. `build_prompt` collapses the document's whitespace runs (`normalize_document`) before the 12,000-character cut. `parse_verdict(text, candidates, finish_reason)` turns a response without text (MAX_TOKENS) into a parse error that keeps the finish reason |
| `probe.py` | `ProbeResult`, `load_probes()`, `run_probes()`, `recall_at()`, `format_report()` | Runs the 57 hand-written probes in `test/fixtures/wz_retrieval_probes.json` and reports recall@K overall and per group. Live — needs an API key, costs ~$0.0004 |
| `pipeline.py` | `Pipeline`, `PipelineOptions`, `PipelineSummary`, `run_pipeline()`, `format_pipeline()`, `app_judge_settings()`, `app_contacts_settings()`, `app_pipeline_options()`, `app_run_key()` | The full run: crawl a portion, send what is ready to the Gemini Batch API, crawl on; dead sites retried once after the pass; contacts written into `companies` as they arrive. See [The pipeline](#the-pipeline) |
| `selection.py` | `WZSelection`, `FULL_SCOPE` | What a pipeline works on: a scope narrowed by the AI Enricher tab's shared filter (country, industry, source, PLZ) or pinned to a drawn sample; junk-flagged websites are never selected. Only the scope is SQL text, the filter values are bind parameters (`WzStore._wz_selection_sql`) |
| `database/wz/scope.py` (in the database layer, so that layer never imports enrichment) | `SCOPES`, `SCOPE_PARTS`, `VERBAENDE_SOURCES`, `NOT_JUNK_SQL`, `scope_sql()`, `scope_parts()` | Which companies a run classifies: named, parameter-free SQL predicates over `companies c`, the only scope names the database layer accepts. See [Which companies a run classifies](#which-companies-a-run-classifies) |
| `service.py` | `Service`, `launch()`, `code_fingerprint()`, `selection_to_json()`, `selection_from_json()`, `main()`, `ServiceNeedsSource`, `REASON_*` | The analysis as a process of its own (`python -m enrichment.wz_classifier.service`), beside the app for weeks. Talks to the app through the one-row table `wz_service`; one per database (advisory lock). See [The analysis as its own process](#the-analysis-as-its-own-process) |
| `gemini_keys.py` | `GeminiKeys`, `NoGeminiEntry`, `as_keys()`, `own_keys()`, `entry_one()`, `fingerprint()` | The Gemini entries of the AI list for the WZ analysis (WZ runs on Gemini only). One Batch API client per key; `clients_for(key_fp)` gives the client of the key that created a job (an old job without `key_fp`: every entry in list order); `run(call, stop_event)` sends a create or an embedding through `shared.llm.retry.run` (minute limit: the server's `retryDelay` or the next entry; daily quota: the entry is out until midnight Pacific time; Stop ends every wait). `from_settings()` raises `NoGeminiEntry` with its message when the list has no Gemini entry |
| `batch.py` | `run_batch()`, `open_database()`, `SCHEMA_OUTDATED`, `BatchOptions`, `JudgeSettings`, `JUDGE_MODELS`, `JudgeProfile`, `JUDGE_PROFILES`, `RunIdentity`, `Resources`, `load_resources()`, `draw_sample()`, `crawl_stage()`, `DocumentSource`, `InteractiveClassifier`, `read_reply()`, `estimate()`, `make_keys()`, `QuotaDayHalt`, `llm_halt()`, `main()` | The batch runner and its CLI (`python -m enrichment.wz_classifier.batch`). Qt-free; a QThread worker can wrap `run_batch` with its own stop event and progress callback. `JUDGE_MODELS` prices the judge models: `gemini-2.5-flash` (served by gemini-3.5-flash-lite since 2026-12-01) only reads and prices old runs (`replaced_by`; `ensure_run` refuses a new run on it), `gemini-3.5-flash-lite` has the Gemini-3 controls (`thinking_level`, no temperature); `PRICE_SOURCE` is dated. See [The batch runner](#the-batch-runner) |
| `batch_jobs.py` | `submit_run()`, `submit_until_done()`, `poll_jobs()`, `cancel_job()`, `enqueued_tokens()`, `RequestRenderer`, `request_key()`, `parse_result_lines()` | Judging through the Gemini Batch API at half the list price: JSONL lines identical to the interactive request, job state in PostgreSQL, idempotent polling, jobs sized to the key's batch enqueued-token limit, `--until-done` rounds. A job records `key_fp` and its input file before `batches.create`, which goes through `GeminiKeys.run` (each entry gets its own upload; a 5xx or no answer is never sent again: the poll finds the job by display name with that key); poll, recover, cancel and refresh use the key that created the job. A 429 without quota details on create is the key's full batch queue (`quota_refused`); every entry at its daily quota is `QuotaDayHalt`, which ends the pipeline's run |
| `report.py` | `build_report()`, `format_report()`, `write_csv()`, `compare_runs()`, `format_show()`, `format_runs()` | Looking at results: run summary, CSV for German Excel, two runs compared, one website's verdicts |
| `export.py` | `export_run()`, `build_script()` | One run as a self-contained, idempotent SQL script for another database |

Tests: `test_wz_retriever.py` (31), `test_wz_judge.py` (43) — 74 offline
checks, no API call; the judge's include whitespace normalisation, checked
against the site fixtures run through the real extractor. The live probe run is a command, not a test; what the
suite pins is that its fixture stays well-formed, since a probe expecting a
retired code would quietly depress recall instead of failing.
`test_wz_storage.py` (51) covers the storage layer and the scope; 48 of its
checks need a PostgreSQL server (the `test_sent_log.py` convention) and are
skipped without one. `test_wz_batch.py` (102) covers the batch runner, the
Batch API mode (including the token cap, quota refusals and `--until-done`
against a fake queue that finishes jobs over several polls), the run lock
with two connections, the report, the CSV and the export with a fake Gemini
client and throwaway databases; its PostgreSQL checks are skipped without a
server.

## One model, one vector space

**The failure this package is shaped around.** An index built with one embedding
model and queried with another returns a confident ranking of noise: no
exception, no NaN, just wrong answers that look right. So the full
`EmbeddingConfig` — model, dimensionality, both task types — is stored in the
index file as a `space_key`, and `WZIndex.assert_compatible()` refuses a query
from any other space. Changing the dimensionality is changing the space; there
is no partial compatibility.

Pilot settings: `gemini-embedding-001`, 1536 dimensions (Matryoshka-truncated
from 3072, re-normalised locally — the API does not re-normalise after
truncation), `RETRIEVAL_DOCUMENT` for the catalog and `RETRIEVAL_QUERY` for site
documents.

## What goes into a code's embedding text

```
Unternehmensberatung
Bereich: ERBRINGUNG VON WISSENSCHAFTLICHEN … | Verwaltung und Führung von …
Diese Unterklasse umfasst die Beratung, Anleitung und praktische …
Diese Unterklasse umfasst ferner: - Zertifizierung des Managements …
Typische Tätigkeiten und Stichwörter: Beratung | Betriebsberatung | …
```

Four decisions worth knowing:

* **Ausschlüsse are excluded.** "Umfasst nicht: Rechtsberatung, siehe 69.10" is
  a paragraph about lawyers; embedding it drags the vector toward exactly the
  codes the sentence rules out. Negations are for the judge, which can read
  them — an embedding cannot.
* **Stichwörter are joined with `|`, never `,`.** 28 804 of the 36 184 official
  search words contain a comma themselves ("Abbauhämmer (handgeführte
  Druckluftwerkzeuge), Handelsvermittlung"), so a comma-joined list reads as
  roughly twice as many, truncated items. The pipe appears in none of them.
* **Abschnitt headings keep their upper case.** German capitalises every noun,
  so no case transform restores them: `.capitalize()` lower-cases the nouns,
  `.title()` upper-cases the prepositions. Shouting costs a few tokens; wrong
  orthography costs the match.
* **Keywords are the truncation buffer.** Under a tight `char_budget` the
  synonym list is cut before the Erläuterung, and the title survives
  unconditionally.

Hand-curation is deliberately *not* implemented. The pilot spec allowed for it
because it assumed only titles were available; the official Erläuterungen plus
36k Stichwörter cover all 983 leaves, so there is nothing to hand-write yet.
If top-K recall misses turn out to concentrate in specific branches, curated
overrides are the documented lever to add — measured, not pre-emptive.

## Building the index

```bash
python -m enrichment.wz_classifier.index --build   # ~$0.07, 31 API calls
python -m enrichment.wz_classifier.index           # print index provenance
```

Last build: 983 codes, 1536 dims, 1 849 540 characters, **$0.069**, and **0
documents hit the 2048-token input limit** — the catalog side of the truncation
risk is empirically zero, so only site documents can overflow.

**Snippets (2026-10-12).** The build also embeds `data/wz2025/wz_snippets.jsonl`
(983 × 4 texts, about $0.09) and stores them in the index as `snippets`.
`WZIndex.search` then scores each code as 0.5 × the cosine to its official
description + 0.5 × the best cosine over its four snippets.
- Measured in the WZ lab (`research/wz2025/KNOWLEDGE.md`, held-out test split):
  - golden reference among the top 10: 88 → 95 % on the lab's dev split;
  - gemini-3.1-flash-lite primary accuracy 70.1 → 74.2 %.
- **No cost per document.** `Candidate.score` and the cached `score_margin` are
  the mixed score.
- **The snippets are part of the index file,** so its sha256, and with it the
  run identity and the retrieval cache, change with them. Old cached candidates
  are never mixed into a run on the new index.
- **Lab parity:** the shipped snippet vectors are the lab's own, so
  `search` reproduces the lab's candidate lists on all 637 lab documents.

## Retrieval recall — 57 probes

`test/fixtures/wz_retrieval_probes.json` holds 57 short German website snippets
whose correct WZ 2025 code is known by construction, across three groups: the
pilot target branches, ordinary Handwerk/SME businesses, and the long tail.

```bash
python -m enrichment.wz_classifier.probe            # ~$0.0004
python -m enrichment.wz_classifier.probe --group longtail --top-k 20
```

| | n | recall@1 | recall@3 | recall@10 |
|---|---|---|---|---|
| **all** | 57 | **98.2 %** | 98.2 % | **100 %** |
| pilot | 24 | 100 % | 100 % | 100 % |
| trade | 24 | 100 % | 100 % | 100 % |
| longtail | 9 | 88.9 % | 88.9 % | 100 % |

**This is a floor check, not an accuracy benchmark.** The texts were written by
the same hand that chose the expected codes, so they are cleaner and more
on-the-nose than a real `CompactSiteDoc`. A high score proves only that the
retriever does not fail on easy input; a *low* score would have been the
informative outcome, because it would mean the judge never sees the right
answer. The real number needs labelled documents (see *Measured in the
research* below, and the adjudicated golden set in
[`research/wz2025/`](../../research/wz2025/README.md)).

**One label was corrected after the first run**, and it is flagged in the
fixture: `rechenzentrum` originally expected `63.10.1` alone, the retriever
answered `63.10.2`, and the retriever was right — the probe text names Housing,
which `63.10.2` covers explicitly as *Colocation-Rechenzentren*, and Hosting,
which `63.10.9` covers. Recall@1 was 96.5 % before the correction and 98.2 %
after. Moving labels after seeing model output is how benchmarks get inflated,
so the change is recorded rather than absorbed.

The single remaining miss is the **Kleingartenverein**, found at rank 9: its
text is about gardening (`81.30.1 Garten- und Landschaftsbau` takes top-1) while
its code is about associations (`94.99.9`). This is the exact failure the eval
stage predicted — a legitimate organisation whose website vocabulary points
somewhere else — and the reason candidates go to a judge instead of the top-1
being taken as the answer.

**Cosine scores cluster in a narrow band: 0.59–0.74 across all 57 probes, right
answers and wrong ones alike.** The Kleingartenverein's wrong top-1 scores
0.587, well inside the range where correct answers also live. The absolute score
is therefore useless as an accept/reject threshold on its own, which is the
concrete case for building confidence out of agreeing signals.

## The judge

`judge.py` decides between the retrieved candidates using the part of the
catalog an embedding cannot represent: the **Ausschlüsse**. "Umfasst nicht:
Rechtsberatung, siehe 69.10" is a negation — it is kept *out* of the embedding
text, where it would pull the vector the wrong way, and put *into* the prompt,
where a language model can act on it. The prompt (`prompts/wz_classify.txt`,
German) also states the three distinctions the taxonomy turns on:
Haupttätigkeit over side mentions, Vermittlung over the product vermittelt, and
Herstellung ≠ Handel ≠ Reparatur.

**Codes are constrained by decoding, not validated afterwards.** The response
schema's enum is exactly the retrieved candidate list plus `KEINER`, so the
model physically cannot emit a hallucinated or retired WZ 2008 code. The parser
re-checks anyway, because the failure it guards against is silent.

**Bias toward assigning a code.** The eval stage caught a judge calling a
university library, an allotment association and holiday apartments
"unclassifiable" when all three have WZ codes. The prompt says outright that an
unusual organisation and a thin document are reasons for *low confidence*, not
for `KEINER`, and that a wrong code is correctable while a wrong `KEINER` loses
the company unnoticed.

**Whitespace runs never reach the model.** In the pilot, 6 of 576 answers
(about 1 %) ran into `max_output_tokens` (4096). Every one was the model
copying a whitespace run of the document into `primary_evidence`
(`"Info \n\t\t\t\t\t…"`) and looping: a full output ceiling paid, no verdict, and
at temperature 0 the same on every retry. `normalize_document` therefore
turns every run of two or more horizontal whitespace characters (spaces,
tabs, NBSP and the other Unicode spaces) into one space, drops whitespace at
line ends and turns three or more line breaks into two. Nothing else is
touched: a single tab or NBSP and every other character stay as they are, and
documents without such runs (the site fixtures, pilot-like samples) render
exactly as before. It runs before the 12,000-character cut, so whitespace no
longer eats the budget. Successful answers used at most 2,005 output tokens
(median 166, p99 about 790), so the pilot commands below also pass
`--max-output-tokens 2048`, which halves what any remaining loop costs.

### Confidence is combined, not self-reported

The judge emits a coarse ordinal (`hoch` / `mittel` / `niedrig`) rather than a
percentage, and `combined_confidence()` folds it together with the retriever's
rank and whether the judge could quote the document. A foreign-language document
caps the result at 0.5. The ceiling is **0.95** — every signal agreeing means
very likely, not certain, and reporting 1.0 would invite a downstream "accept
only certain" rule that nothing here can satisfy.

### Live check on five probes — and what it found

| probe | retriever top-1 | judge | |
|---|---|---|---|
| Unternehmensberatung | 70.20.0 | 70.20.0 | ✅ |
| Handelsvertretung | 46.14.9 | 46.14.9 | ✅ |
| Universitätsbibliothek | 91.11.0 | 91.11.0 | ✅ |
| Ferienwohnungen | 55.20.2 | 55.20.2 | ✅ |
| Kleingartenverein | 81.30.1 | 81.30.1 | ❌ (`94.99.9` was candidate 9) |

The bias works: nothing came back `KEINER`, and the library and holiday flats
that the eval stage saw called unclassifiable both got codes.

**The failure is the informative half.** On the Kleingartenverein the judge did
not correct the retriever — it *agreed with it, at `hoch` confidence*, with
`94.99.9` sitting in its candidate list at rank 9. Both methods read the same
gardening vocabulary and both concluded gardening.

That has a direct consequence for `combined_confidence()`: agreement between
retriever and judge is only a useful signal when the two can fail
*independently*, and here they cannot, because both read the same text. All five
live cases scored **0.95** — the four right ones and the wrong one alike. On
this sample the confidence number has no discriminating power at all.

So the current formula is a starting point to be measured, not a solution. The
pilot's job is to find out whether that saturation holds on real documents; if
it does, the signals have to come from somewhere the document text is not the
only input — model escalation disagreement, or the retriever's score margin
between candidate 1 and candidate 2 rather than its rank.

### Judge profiles (`batch.JUDGE_PROFILES`, `wz.judge_profile`)

A profile is a prompt, its answer shape and a post-filter. The app switches
between two profiles in the WZ block of the AI Enricher; the command line has
`--judge-profile`.

| profile | model | prompt | answer shape | post-filter | test golden L5 | per base, batch |
|---|---|---|---|---|---|---|
| `standard` | `wz.judge_model` (gemini-3.1-flash-lite) | `prompts/wz_classify.txt` (V4) | V4 schema | none | 74.2 % | ~$1,320 |
| `short` | gemini-2.5-flash-lite | `prompts/wz_classify_short.txt` | `wer` first, a quote (`zitat`) before each secondary code | drops secondaries the model rates `niedrig` | 68.0 % | ~$545 |

Both rows are measured with the snippet index on the WZ lab's held-out half
(`research/wz2025/KNOWLEDGE.md`).
- **Run identity.** A `standard` run stores no profile, so its key is the one
  it had before profiles existed. A `short` run adds `judge_profile` to the
  key and to `wz_runs.judge_profile`.
- **Collected batch jobs** rebuild the profile with `JudgeSettings.from_run`, so
  they read their answers with the right floor.
- **Mismatch guard.** `load_resources(profile=...)` reads the profile's prompt,
  and `RunIdentity.of` refuses settings over another profile's prompt.

## Hybrid retrieval

Off by default (`--retrieval vector`); `--retrieval hybrid` turns it on. The
vector ranking is fused with a lexical one by reciprocal rank fusion: a code
scores `1 / (60 + vector rank) + w / (60 + lexical rank)`, `w` being
`--lexical-weight` (default 0.2). The lexical side is BM25 over character
5-grams (`lexical.py`), because German compounds share their parts, not their
whole ("Zahnarztpraxis" on a site, "Zahnarztpraxen" in the catalog). It reads
the vector ranking's top 50 (`HYBRID_VECTOR_DEPTH`) from the retrieval cache;
an entry cached shallower is embedded again once.

`--detailed-candidates N` shows the first N candidates with their Erläuterung
and Ausschlüsse and the rest as one title line, so a run can offer 20
candidates for about 12 % more prompt.

Measured on the 397 adjudicated golden documents (2026-10-10): share whose
reference code is among the candidates.

| retrieval | top 5 | top 10 | top 15 | top 20 |
|---|---|---|---|---|
| vector (gemini-embedding-001) | 79.1 % | 87.2 % | 92.2 % | 93.5 % |
| vector (gemini-embedding-2) | 77.1 % | 85.4 % | 88.9 % | 90.2 % |
| BM25 5-grams alone | 28.7 % | 42.6 % | 50.9 % | 56.4 % |
| hybrid, w = 0.1 | 79.6 % | 88.9 % | 92.9 % | 95.5 % |
| hybrid, w = 0.2 (default) | 77.3 % | 89.4 % | 94.2 % | 96.2 % |

The hybrid rows are the shipped code (`fuse` over the vector top 50). The two
golden halves (even and odd documents) agreed within two points in the
prototype. The weight was chosen on the same 397 documents, so treat a point
either way as noise. gemini-embedding-2 was measured with a freshly built index and is not
used.

Both settings are stored in `wz_runs.candidate_config` (JSON, NULL for the
default) and are part of `config_key`; a hybrid config records
`LEXICAL_VERSION`, so a change to the tokenizer makes a new run instead of a
silently different one.

## Contacts from the Impressum

A separate stage of a run: `--stage contacts` on its own, or `--stage all
--contacts` (crawl, classify, then contacts). It reads the CEO, their
gender, the e-mail and the postal address from each site's condensed
Impressum (`CompactSiteDoc.impressum`, kept by the crawl: about 2,000
characters around "Geschäftsführer", "Inhaber", "Vorstand" ...) with one
short request per distinct Impressum to `--contacts-model` (default
gemini-2.5-flash-lite, no thinking, temperature 0, 512 output tokens). The
prompt, `prompts/wz_contacts.txt`, carries the rules of the enrichment's
`impressum_contact_analyzer.txt` part A, with the Geschäftsführer ahead of a
Präsident or Vorsitzender and a rule for sole owners named without a role.

Why separate: measured on 474 sites (2026-10-11), the same block in the WZ
judge's own call changed about 8 % of the primary codes beyond the model's
run-to-run noise (3.5 %) and cost about $407 over the base; the separate call
costs about $160 in batch mode, leaves the WZ answer alone, and found the
known CEOs as often (82.8 % against 81.2 %; Verbände 81 % against 75 %).

What it reads: the run's coded and refused verdicts whose crawled document
still matches, without a successful read of it, and fewer than 3 failed
reads. A site without an Impressum is answered "nothing found" without a
call; identical Impressums (a chain's branches) share one request. The answer
goes into `wz_site_results.contacts` only (JSON: `status`, the part-A fields,
`content_hash`, `model`, `prompt_sha256`, `mode`), and its spend into the
run's `contacts_*` counters: verdicts, codes, pointers, attempts, the WZ cost
and the run's status never move. A WZ re-store keeps the contacts of the same
document and drops those of an older one. The contacts settings are no part
of the run's identity.

`companies` changes only on `publish` (or `contacts ID`), through
`enrichment.result_mapping.impressum_to_result` and
`update_company_unified_enrichment`, the enrichment's own code: a CEO at
confidence 0.7 or above and only where `ceo_name` is empty or `unavailable`;
the e-mail replaces an OSM row's and fills other rows only where empty;
address, PLZ, city and country only where empty. Applying twice changes
nothing. A website whose every company already has a CEO and an e-mail is not
read at all (150,716 of 2.4M websites, ~$7): the read would only fill an
address, which is almost always there, and refresh a stale OSM e-mail. It reads and writes 500 websites at a time (`APPLY_BATCH`), each
page in one transaction (`update_companies_unified_enrichment`), so a full
run is neither held in memory nor committed once per website.

`--contacts-mode batch` sends the requests through the Gemini Batch API at
half the price. A batch job runs one model, so contacts travel in jobs of
their own (`wz_batch_jobs.task = 'contacts'`, the contacts model, the
prompt's sha256; display names `wz-r<run>-c<hex>`), counted against the
enqueued-token cap of their model. They share the WZ jobs' machinery: the
JSONL renderer, submission under one budget, the saved results file, the
hold on unreadable lines, 5xx releases (the third becomes a failed read),
orphan recovery, `batch status / poll / cancel / recollect / abandon`, and
`--until-done` rounds. Collecting one writes only contacts and their spend;
it never finishes, holds or re-opens the WZ run, and an open contacts request
never keeps a site from being classified. `batch status` shows each job's
task and model.

`estimate --contacts` adds the stage's reads (an upper bound: sites without
an Impressum need none) and their price at the tokens measured on 474 sites,
and a `--budget-usd` for `--stage all --contacts`. `report` shows a contacts
section once the run has read any: reads, failures, CEOs and e-mails the
apply rules accept, the stage's spend, and each model and prompt version
used (a WARNING when there is more than one). `batch export` carries the
contacts and the `contacts_*` counters.

## Which companies a run classifies

`database/wz/scope.py` holds named, parameter-free SQL predicates over `companies c`. The
database layer accepts no other name (`ValueError`), so a predicate can never
be assembled from input. `eligible` is the default; `all_sites`, the whole
base, is only ever named explicitly and every paid round of it still answers
to `--budget-usd`. **`eligible`** is the union of two parts:

| part | predicate |
|---|---|
| `verbaende` | `c.source IN ('verbaende.com', 'verbaende Leads', 'verbaende Partners')`: association members, a real organisation behind every website |
| `osm_contact` | `c.source LIKE 'osm%'` with a `ceo_name` that is set, not empty and not `unavailable`: OSM rows a campaign can personalise |
| **eligible** | either part (a website can be in both) |

**`all_sites`** is every company with a website that `JunkWebsiteValidator`
has not flagged (`COALESCE(c.junk_website, FALSE) = FALSE`; NULL counts as
not junk), split by source into four parts that cover every row. A website
shared by a junk row and a clean row is in the scope through the clean row.
`--part-weights overture=1` draws a sample from one source alone.

| part | predicate (each `AND` not junk) |
|---|---|
| `verbaende` | the Verbände labels above |
| `osm` | `c.source LIKE 'osm%'` (every OSM category) |
| `overture` | `c.source = 'overture'` |
| `other` | any other source, or none |
| **all_sites** | any part |

On a base of about 2.4 million websites the scope is counted in 44 s and its
parts are read in 22 s.

**Source labels differ between databases.** The same association rows carry
`verbaende.com` in one database and `verbaende Leads` / `verbaende Partners`
in another, and a predicate that stops matching does not fail, it shrinks the
run. So every label lives in one constant (`VERBAENDE_SOURCES`),
`count_wz_scope` reports each part on its own so a zero is visible, and
`test_wz_storage.py` pins the predicate text.

The predicates contain `%` (`LIKE 'osm%'`), which psycopg2 reads as a
placeholder in any statement executed with parameters. `WzStore` doubles it
in one place (`WzStore._wz_scope_sql`).

## Storage

Verdicts live in PostgreSQL, in seven tables created by the Alembic baseline
revision when the app starts (method list and table details in
[`database/README.md`](../../database/README.md#wz-2025-classification-postgresql-only));
two of them, `wz_batch_jobs` and `wz_batch_requests`, hold the state of
Gemini Batch API jobs:

* **Keyed by website.** A code is a function of (website document,
  classifier configuration), and `site_crawl_cache` is keyed by website too,
  by the `companies.website` value exactly as stored. Companies resolve through
  `companies.website` at read time, so a company added after a run still gets
  its site's codes.
* **A run is a classifier configuration.** `wz_runs.config_key` is a sha256
  over the classifier version, WZ version, judge model, thinking budget or
  level, temperature, max_output_tokens, top_k, execution mode, variant tag,
  the sha256 of the prompt text, of `catalog.json` and of the index file, and
  the embedding space key (`batch.RunIdentity`). Every component is also a
  column of `wz_runs`. Storage takes the fields and the key, and the same
  configuration resumes the same run (`get_or_create_wz_run`). A key whose
  stored settings differ raises, because it means the key was computed from
  the wrong fields.
* **The newest published run wins.** `wz_site_current` points every website
  at the coded or refused verdict of the newest published run that has one.
  "Newest" is the most recently *created* configuration, i.e. the highest run
  id. Publish order does not matter, so an older run republished never wins.
  A newer refusal replaces an older code; an error never becomes current.
  Publishing, unpublishing and deleting a run recompute the affected
  pointers, and old runs stay intact for `compare_wz_runs`.
* **A newer run's verdict on an older document still wins.** It beats an
  older run's verdict on the site's current document until the newer run
  re-classifies the changed site, which its queue picks up. That is
  deliberate. A newer configuration exists because it judges better, most
  content changes are cosmetic, the staleness heals as soon as that run
  resumes, and choosing the pointer per site by document freshness would let
  an outdated configuration, re-run for a comparison, take over sites at
  random.
* **The queue** (`get_wz_docs_to_classify`) is every site whose cached
  document has status `ok` and that the run has not judged, or judged for
  different content, or failed on fewer than `max_attempts` (3) times. An
  error never overwrites a coded or refused verdict of the same run. When a
  site's *new* content keeps failing, its errors are counted next to the old
  verdict (`pending_*`). After `max_attempts` the site leaves the queue and
  counts as failed, while its old codes and pointer stay.
* **Nothing is paid for twice.** `get_wz_reusable_results` hands back the
  run's verdict for an identical document, and `wz_retrieval_cache` keeps the
  top-K candidates per website, embedding space and index file, so a re-run
  with another judge does not embed again and runs in different spaces never
  evict each other.
* **Busy is retryable.** A write that waits longer than `WZ_LOCK_TIMEOUT`
  (30 s) for a lock another PC holds raises `database.wz.WZBusyError`
  having written nothing. The batch backs off and repeats the same write
  (`batch.retry_busy`).

Documents cached before `CompactSiteDoc.language` existed carry
`language=""`. The batch recomputes it with `assemble.detect_language` before
judging, as the research corpus did, or the judge's `language_mismatch` check
would never fire.

## The analysis as its own process

The app does not run the pipeline inside itself: it runs for weeks while the user sets up profiles and sends campaigns, so it
lives in a process of its own, `service.py`, started by the WZ group of the
AI Enricher tab.

**How it works**
- **Start.** The app writes its request into the one-row table `wz_service`
  (`desired = run`, the selection, the budget for the whole request, the
  judge profile) and starts `python -m enrichment.wz_classifier.service` in a
  minimised console window titled "WZ-Analyse" (`launch()`).
- **Messages for the app.** `launch()` raises `ServiceNeedsSource` in a frozen
  build; the stop reasons the app shows translated are the `REASON_*`
  constants (the pipeline uses them too). Any other `last_error` (a
  technical failure) is shown as it is.
- **Schema.** The service never migrates: the app does that at start.
  WZ tables older than the code (or missing) end the request as `failed`
  with `batch.SCHEMA_OUTDATED` ("start the app once on it") as its
  `last_error`, before anything runs; the service opens its connections with
  `open_database(config, refuse_outdated=False)` so it can report that
  instead of exiting.
- **Config.** The service reads `config.json` read-only 
  (`config_manager.ReadOnlyConfig`; a file it cannot use is read from its `.bak`), never through
  `ConfigManager`, which migrates, saves and quarantines the file the app
  owns. Missing `wz` settings fall back to
  `shared.app_config.WzConfig`.
- **Running.** The process holds the advisory lock `0x575A5356` ("WZSV") for
  its whole life, so a second service exits at once. Every 15 s it writes a
  heartbeat, its state and the pipeline's counters. Its log is
  `logs/wz_service.txt`.
- **Stop** from the app sets `desired = stop`; Ctrl+C in the console does the
  same. The current step finishes, and jobs at Google are collected by the
  next start.
- **Budget.** `spent_usd` adds up across the processes of one request, so a
  restart never starts the budget again from zero. A new request resets it:
  after a Stop (or a failure), Start asks whether to continue the request
  (spending kept) or to start a new one (spending from $0).
- **Code updates.** When a file of `enrichment/`, `database/`, `shared/`,
  `prompts/`, `data/wz2025/` or `config_manager.py` changes on disk (an
  update) and has settled (the same new `code_fingerprint()` at two
  heartbeats in a row, so never in the middle of a checkout), the
  service stops gracefully, reports `restarting` and starts a fresh copy of
  itself. `restarting` is not a final state: with a fresh heartbeat the app
  counts the request as alive and offers no resume meanwhile; if the copy
  never comes back, the heartbeat ages and the request shows as
  interrupted. A copy that finds the request stopped meanwhile reports
  `stopped`.

**The app's side**
- `controllers/wz_service_controller.py` and `ui/widgets/wz_service_status.py`.
- The status bar shows the state every 30 s.
- On start, an analysis that was asked to run but has no process (reboot,
  closed window, failure) is offered for resuming.
- `companies_updated` counts the companies whose contacts the analysis
  filled, across processes, so the app knows when to reload its campaign
  data.

## The pipeline

`run --stage all --until-done` in batch mode (and the analysis service) runs
`pipeline.py`. Crawling the whole base first would take
about two weeks at ~2 sites/s and leave the Batch API idle that long; the
pipeline works in ticks instead, each one:

1. collects the run's finished jobs, verdicts and contacts (`poll_jobs`);
2. writes the contacts read since the last tick into `companies`, empty
   fields only (`apply_run_contacts(pending_only=True)`, marked with
   `contacts_applied_at`);
3. submits the next page of the selection's classification queue, as far as
   the key's batch queue and the budget allow (`submit_run`);
4. submits the contacts queue of what is classified (`submit_contacts`);
5. crawls the next portion (2,000 websites, ~15 minutes), first flagging
   what `JunkWebsiteValidator` rejects (directories, chains, wikipedia):
   those get `junk_website` and leave every selection.

Once the selection is crawled, every website found dead until then is
crawled once more while Gemini works; after that the ticks only collect and
submit until nothing is queued or in flight. The run is published at the
start, so verdicts become current as they are collected.

* **What it works on** is a `WZSelection`: the scope (`all_sites` for the
  full run), the AI Enricher filter, or a drawn `--sample`, read from the
  database page by page (`next_wz_uncrawled`, `get_wz_selection_queue`,
  `get_wz_selection_contacts_queue`), so 2.4M websites never sit in memory.
* **A new classifier never pays twice (the app's mode).** Another judge
  profile, or an update shipping a new prompt, `wz_index.npz` or catalog,
  is a new run identity and so a new run. The app runs the pipeline with
  `PipelineOptions.skip_classified` (CLI: `--skip-classified`; off by
  default, so a research run still classifies its whole selection): the
  queue skips websites whose current verdict another run gave and those
  with a judge request open in any run; the jobs of every run are
  collected (`poll_jobs(run_id=None)`), held against the budget at their
  worst case and counted at their actual cost; contacts are read on the
  row of each website's current verdict (`get_wz_current_contacts_queue`)
  and applied for every run involved. Chosen over merely keeping the old
  run's websites out of the queue: that would leave its open jobs
  uncollected and their verdicts, contacts and cost lost until someone
  ran `batch poll` by hand.
  The crawl follows the `--sample` hash order.
* **State** is the database alone: crawl cache, verdicts, batch jobs. Stop
  and start again and it continues; documents in flight are never sent twice
  (tested by stopping after two crawls).
* **Money.** One ledger for verdicts and contacts. A job holds its worst case
  until collected, then its actual cost; jobs an earlier session left at
  Google are held from the start. A spent budget (`BudgetReached`) stops the
  paid part only: the crawl, which is free, goes on, and the pipeline stops
  (`stopped`) once nothing else can move.
* **The network.** When the crawl's circuit breaker trips (most recent
  crawls failed at the network level), the pipeline asks the internet
  directly (`internet_works`: Google, Cloudflare, Wikipedia). If it works,
  the sites that failed together are dead and are crawled again with the
  breaker off, so they are recorded and get their one retry after the pass.
  If it does not, the pipeline waits 1, 2, 4 … up to 30 minutes and crawls
  on: a night without internet costs time, not sites. The retry of dead
  sites runs with the breaker off (`crawl_stage(recrawl=True)`): retried
  dead sites fail together by nature, and with the breaker on they would
  stop the pipeline there.
* **Usage tiers.** Google upgrades a key by itself (Tier 2 at $100 paid
  and 3 days since the first payment, Tier 3 at $1,000 and 30 days), and
  every tier has its own batch queue per model (`batch.MODEL_ENQUEUED_TOKENS`:
  the lite models 10M / 500M / 1B tokens, gemini-2.5-flash 3M / 400M / 1B)
  and its own monthly spend cap (Tier 1 $250, Tier 2 $2,000). The app runs
  `wz.batch_tier = "auto"`: start at Tier 1's queue and, while websites wait
  for room, ask for the next tier's every 6 hours. Google takes the job
  (more tokens in its queue than the old tier allows: the key was upgraded,
  and the pipeline stays there) or refuses it for free (back to the tier
  before). A refusal outside a probe halves the room asked for and each job
  taken doubles it back, as the `--until-done` rounds do.
* **The spend cap.** When Google refuses jobs (or the embedding calls) with
  nothing of the run in its queue, the account's monthly cap is the usual
  cause; it lifts with the month or a higher tier, so the pipeline waits
  1, 2, 4 … 60 minutes and tries again instead of ending the run.
* **Ends** `completed` when nothing is queued or in flight; `stopped` on a
  stop, a spent budget or jobs finished at Google that cannot be collected
  (held: `batch status`, `batch recollect`); `failed` when a submission
  fails or the key is refused. Quota refusals never end it (see the spend
  cap above).

## The batch runner

`python -m enrichment.wz_classifier.batch` crawls and classifies a sample of a
scope, stores every verdict, and reports, compares and exports the result.
Every command takes `--config PATH` (database settings and the Gemini key,
read without ever rewriting the file) and `--db-name NAME`.

| Command | Does |
|---|---|
| `estimate` | What a `run` with the same options would crawl, judge and cost. Read-only: creates nothing, not even the WZ tables |
| `run` | `--stage crawl\|classify\|all`. Refuses without `--yes`, and the classify stage refuses without `--budget-usd` (exit 2). Batch mode: `--max-enqueued-tokens` (the key's batch queue limit, default Tier 1's 3,000,000), `--until-done` (round after round until the queue is empty, `--interval` seconds between polls) |
| `batch status \| poll [--wait] \| cancel JOB \| recollect JOB \| abandon JOB` | Gemini Batch API jobs: state, collecting results, cancelling, re-reading a held job's saved results, giving up on a job whose results never arrive |
| `runs`, `publish ID`, `unpublish ID` | The runs; publishing makes a run's verdicts current, and applies its stored contacts to `companies` |
| `contacts ID` | Applies a run's stored contacts again, e.g. on a database the run reached by `export` with its `published` flag already set |
| `run ... --stage contacts [--contacts-model M] [--contacts-mode interactive\|batch] [--until-done]` | The contacts stage of an existing run (the judge flags name it); `--stage all --contacts` runs it after classifying under the same `--budget-usd` |
| `compare A B` | Primary codes of two runs on the documents both judged |
| `show WEBSITE` | Every verdict of one website: codes, titles, confidence, evidence, model, date |
| `report ID [--csv PATH]` | Summary of a run and a CSV for German Excel |
| `export ID --out FILE.sql [--with-crawl-cache]` | A SQL script that applies the run to another database |

**What a run is.** Model, thinking setting, temperature, max_output_tokens,
top_k, `--mode` and `--variant` are all part of the run identity
(`RunIdentity`), together with the hashes of the prompt template,
`catalog.json` and the index file as read (a CRLF checkout hashes like LF).
The same command resumes the same run; a changed prompt, catalog or index
starts a new one. Gemini 3 judges are sent no `temperature` at all: Google
deprecated the sampling parameters for Gemini 3 on 2026-07-21 and will reject
them on upcoming models. They run at their default 1.0, which is what the
run records; `--temperature` defaults to that for them (0 for 2.5 models),
and any other value is refused. `--thinking-budget` (2.5 models) or
`--thinking-level` (Gemini 3) is required, because the model's default thinking is recorded
nowhere and changes the cost several-fold.

**One process per run.** Two `run` invocations of the same configuration
(two terminals, two PCs) would both read the queue before either records a
job, and both send and pay for the same documents. So `run` takes a
PostgreSQL advisory lock on the run's `config_key` before it does anything,
crawl included, and holds it until it returns (through all rounds of
`--until-done`). A second `run` is refused at once (exit 1) with the
holder's pid, application and address; nothing is created. The lock goes
with the connection, so a crashed process frees it. `batch poll` from
another terminal still collects the run's results, but leaves finishing the
run to the process that holds it.

**Which websites.** `--sample N --seed S` draws a deterministic sample,
stratified by scope part (`--part-weights verbaende=0.5,osm_contact=0.5`;
default proportional to the parts' sizes). Each part's websites are ordered
by `md5(website|seed)` and the first ones taken, so the same command picks
the same sites on any PC, a resume continues the same sample without storing
it, and a larger sample with the same seed and weights contains the smaller
one. When equal weights leave a remainder (5 sites at 50/50), the extra site
goes to the scope's first part (`verbaende`), always: the split depends on
the scope's fixed part order, never on the order of keys in a dict, so
`report` drawing the sample again from the run's notes gets the same
websites as `run` did. The run's notes record N, seed and weights, one JSON
line per invocation, with the number of websites drawn and the sha256 of
their sorted list (`Sample.digest`); `report` draws the sample again from
them and checks the digest. Without `--sample` the whole scope is used, in
hash order, so an early stop still leaves a random subset done.

**Crawl.** Websites of the sample without a `site_crawl_cache` row are
fetched on at most 8 threads (`--crawl-workers`, default 6, about 2 sites/s;
the native HTML parser segfaults above 8) over HTTP only; the main thread
stores every document. On a database whose crawl cache is empty a pilot
crawls its whole sample first; about 79 % come back usable. A site that
fails at the network level (`http:timeout`, `http:connection`) is held back
until a later site comes through, which shows the connection works. When
16 of the last 20 sites fail that way, the local network is presumed down:
the crawl stops and those sites are not recorded as dead, so a later run
crawls them again. A shorter drop (3 or more such failures in a row, then a
site that comes through) does not stop the crawl, but those sites are not
taken for dead either: each is crawled once more, and only one that fails
again with the connection working is recorded dead. A drop at the very end,
with nothing after it, leaves its sites uncrawled.

**Interactive judging** (`--mode interactive`, `--workers`, default 4, at
most 16). Each document is retrieved (cached candidates, else embedded) and
judged in a bounded pool. Before a call is sent its worst case is reserved:
the prompt's UTF-8 byte count plus 1,000 tokens at the input price, and
`max_output_tokens` at the output price. Spent plus reserved never passes
`--budget-usd`, however many workers run. Thinking tokens count as output,
cached tokens are priced at the cache rate. Results are stored in batches of
at most 50 as they arrive. Ctrl+C stops sending, waits for the calls in
flight, stores them and marks the run `stopped`; a second Ctrl+C abandons
the calls in flight. Any other error that breaks the run first books and
stores the answers that finished in flight. How failures are treated:

| Failure | Billed? | What happens |
|---|---|---|
| HTTP 429 / RESOURCE_EXHAUSTED | no | retried with exponential backoff; still refused: the run stops `quota_exhausted` |
| connect error (request never sent) | no | retried with backoff; still failing: the run stops `failed` |
| HTTP 5xx (server failed) | no | retried with backoff; still failing: no error row, no attempt, the document stays queued; 3 such documents in a row stop the run (`stopped`) |
| 401 / 403 / 404, or a 400 that refuses the key or account (`API_KEY_INVALID` ...) | no | the run stops `failed` at once, nothing is recorded |
| read timeout or reset after sending | maybe | an `error` result (`attempts + 1`) for a later run; its worst case counts against the budget |
| another 400 (about this request) | no | an `error` result (`attempts + 1`) |
| MAX_TOKENS without text, unreadable answer | yes | an `error` result whose tokens are counted |

Ten failures in a row stop the run too.

**Batch API judging** (`--mode batch`, `batch_jobs.py`). The same documents,
candidates and prompts go into one JSONL line per distinct document,
`{"key": sha1(website)[:16], "request": ...}`, where `request` is the exact
body the SDK sends for the interactive call (rendered through the SDK
itself; `test_a_batch_line_is_the_interactive_request` pins it). Lines are
split into jobs of `--job-size` (default 10,000), uploaded with the Files
API and submitted with `client.batches.create`. A job's worst case at batch
price must fit the budget, or it is not submitted. Before anything is
uploaded the job and its key → website mapping are in PostgreSQL, so a
restart between submitting and polling loses nothing, and a job whose
creation was cut off is found again by its display name. `batch poll` maps
the results back by key (in any order), reads each through the same
`read_reply`, prices it at the batch price (`PRICE_SOURCE` names the page and
date), and stores it with `store_wz_batch_results`, which claims, stores and
counts each line in one transaction: polling twice never stores or counts
twice. Lines with a 4xx error, lines missing from the results, and the open
lines of a failed or expired job become error results (`attempts + 1`), so
a later `run` resubmits them; a line that failed with a 5xx and the lines of
a cancelled job go back without an attempt. A document whose line fails with
a 5xx a third time becomes an error result (`attempts + 1`), so one the
backend always fails on cannot come back forever. Once all its jobs are settled
the run is finished, unless websites still wait (below).

**The key's batch queue is limited.** Google caps the tokens a key may have
enqueued in batch jobs at once, per model ("Batch enqueued tokens",
https://ai.google.dev/gemini-api/docs/rate-limits, read 2026-10-04). For
gemini-2.5-flash:

| Tier | Enqueued tokens | Qualifies with |
|---|---|---|
| 1 | 3,000,000 | a billing account |
| 2 | 400,000,000 | $100 paid and 3 days since the first payment |
| 3 | 1,000,000,000 | $1,000 paid and 30 days |

A job over the limit is refused with `429 RESOURCE_EXHAUSTED` at creation;
the first 1,000-site pilot hit it with one job of 953 lines (about 4.6M
tokens). So every line's input is estimated at 3 UTF-8 bytes per token (the
pilot's German prompts measure about 3.75, so this overstates on purpose),
each job records its estimate (`wz_batch_jobs.estimated_tokens`), and a
submission fills at most 90 % of `--max-enqueued-tokens` (default 3,000,000)
together with this database's jobs of the same model that are still pending
or running. What does not fit stays in the queue: nothing is recorded for
it, no attempt is spent, and the run stays `running`. At Tier 1 that is about
450 typical documents (18 KB prompts) per round; `estimate` shows the rounds
and warns when there are more than 25 (the whole scope needs Tier 2). Jobs
the database does not know (another database or tool on the same key) are
not counted: lower `--max-enqueued-tokens` if they exist.

A 429 on upload or creation is the same condition, not a failure: the job's
websites go back unattempted, its input file is deleted, and the run stays
`running`. Any other failed upload (a dropped connection, a 5xx) is retried
with backoff before the job counts as failed: no job exists yet, so a retry
costs nothing. A 4xx or a refused key is not retried.

`run --mode batch --until-done` keeps going until the run's queue is empty:
it submits what fits, polls every `--interval` seconds (default 60) until a
job finishes and frees room, submits the next round, and so on; at Tier 1 a
10,000-site run takes about 18 rounds. One `--budget-usd` covers all rounds:
a job holds its worst case until it is collected, then its actual cost, so
the budget needs the expected cost plus one round's worst case (`estimate`
suggests it). After a 429 although nothing of this database is queued, the
next round asks for half the room and waits longer (twice the interval, then
4x ... up to 30 min); after 5 such refusals in a row the run ends
`quota_exhausted`. Each round in which Google takes a job doubles the room
again, up to `--max-enqueued-tokens`, so a passing squeeze does not halve the
rest of the run. Two rounds in a row that come back with nothing but 5xx
line errors end the run `stopped`: the batch backend is failing, and going on
would only spend attempts. A 401, 403 or refused key while polling ends the
run `failed` at once (`BatchAccessError`; `batch poll` prints it and exits 1)
instead of polling forever; jobs already at Google stay open for a later
`batch poll`. Ctrl+C stops submitting and waiting; jobs already
submitted keep running at Google and `batch poll --wait` collects them (the
run then ends `stopped`). A budget that cannot cover another job once
nothing is in flight ends the run `stopped`.

A run is `completed` only when its last submission left nothing behind: no
website waiting for room, none refused by the budget, none waiting for an
identical document in flight. `batch poll` reads that from the run's notes
(one `{"event": "submit", ...}` line per submission) when it collects the
run's last job; with websites still waiting the run stays `running`.

A job is released (its documents go back to the queue) only when Google
provably does not have it. A creation answered with a 4xx created nothing.
A creation that timed out or got a 5xx may have created the job, so it stays
in flight and the poll looks for it by its display name after an hour; it is
released only if a complete listing does not show it. A listing that fails,
or stops at 2,000 jobs, releases nothing. Nor does any poll while another
process holds the run's lock: a PC that slept for hours between recording a
job and creating it may still create it, so the job is left to that
process. And the submitter itself re-checks, in the same statement that
records the upload and again the remote name, that its job is still open:
one released meanwhile (`batch abandon` from another PC) is not created, or
is cancelled at once if it was.

Reading the results is built to never turn paid answers into errors:

* A response is read the way the SDK reads an interactive one
  (`_from_response`), which ignores fields the installed SDK does not know;
  a field Google adds later costs nothing.
* The file is split on `\n` only, so a U+2028 or U+0085 inside an answer does
  not cut its line in two.
* The downloaded file is saved before it is parsed, to
  `<app data dir>/wz_batch_results/<display name>.jsonl` (`--results-dir` to
  choose another folder), with its path and sha256 on the job. A later poll
  reads the saved copy instead of downloading again.
* **Held jobs.** When more than 10 % of a job's lines, and at least 5, cannot
  be read (not JSON, no or unknown key, an unreadable response or answer) or,
  for a succeeded job, are missing, nothing is stored and nothing goes back
  to the queue: the job is *held* and the poll says so. An answer cut at
  MAX_TOKENS does not count: it is that document's failure (an error result),
  not a sign the format changed. Look at the saved file, then
  `batch recollect JOB` reads it again (after a fix), or
  `batch recollect JOB --force` stores what is readable and turns the rest
  into error results.
* `batch abandon JOB` releases a job whose results can never be downloaded:
  its websites go back to the queue without an attempt. It refuses a job
  still running at Google unless `--force` (its answers would be paid for and
  lost); cancel such a job first.
* NUL characters and lone surrogates in the judge's text are removed or
  replaced before storing; PostgreSQL rejects them, and one of them would
  fail a whole store batch.

### The 1,000-site pilot

```bash
C=/path/to/config.json    # database settings and the Gemini entries (llm.entries), read-only
# The judge settings are part of the run identity: the same in every step.
M="--judge-model gemini-2.5-flash --thinking-budget 0 --temperature 0 --max-output-tokens 2048"
W="--seed 20261003 --part-weights verbaende=0.5,osm_contact=0.5"

# 0. Canary: 5 sites of the same sample, end to end, for a few cents
python -m enrichment.wz_classifier.batch run --config $C $M --mode batch \
    --sample 5 $W --stage all --yes --budget-usd 1
python -m enrichment.wz_classifier.batch batch poll --config $C --wait --interval 120
python -m enrichment.wz_classifier.batch report RUN --config $C

# 1. What the 1,000 will do and cost, and in how many rounds (read-only)
python -m enrichment.wz_classifier.batch estimate --config $C $M --mode batch \
    --sample 1000 $W

# 2. Crawl the sample, embed, and submit round after round until every site
#    is judged (Tier 1: ~450 documents per round, so 2 rounds). The budget
#    covers all rounds; a round in flight holds its worst case (prompts
#    reach ~34 KB), so give at least $10; expected spend ~$1.
python -m enrichment.wz_classifier.batch run --config $C $M --mode batch \
    --sample 1000 $W --stage all --yes --budget-usd 10 --until-done --interval 300

# 3. Look at it
python -m enrichment.wz_classifier.batch runs --config $C
python -m enrichment.wz_classifier.batch report RUN --config $C --csv wz_pilot.csv

# 4. Hand it to another database
python -m enrichment.wz_classifier.batch export RUN --config $C \
    --out wz_run.sql --with-crawl-cache
psql -v ON_ERROR_STOP=1 -h HOST -U USER -d DATABASE -f wz_run.sql
```

**Acceptance check: batch against interactive.** The Batch API should give
the same answers as interactive calls. Judge about 100 of the same documents
interactively, in a separate run (the mode is part of the run identity), and
compare. A 100-site sample with the same seed and weights is contained in
the 1,000-site sample, so no crawl is needed and the cached candidates are
reused:

```bash
python -m enrichment.wz_classifier.batch run --config $C $M --mode interactive \
    --sample 100 $W --stage classify --yes --budget-usd 1
python -m enrichment.wz_classifier.batch compare BATCH_RUN INTERACTIVE_RUN --config $C
```

Expect at least 97 % identical primary codes; `compare` lists every
difference. Publish the run only after that (`publish RUN`): until then no
website's current codes change.

**The canary** (step 0) is part of the same run: a 5-site sample with the
same seed and weights is contained in the 1,000-site sample, so step 2
resumes that run and does not judge those 5 again. It is there to see one
real job submitted, polled and stored before money is committed.

**Scaling to 10,000** is the same `run` with `--sample 10000` and the same
seed and weights: the run resumes, the sites it already judged stay, and only
the new ones are crawled and submitted. `estimate` then prices the rest with
the cost measured on this database and shows the rounds: about 18 at Tier 1,
each waiting for the previous job, so `--until-done` runs for hours; at Tier
2 (`--max-enqueued-tokens 400000000`) it is one round. With `--until-done`
the budget needs the expected cost plus one round's worst case; without it,
every job's worst case at once.

```bash
python -m enrichment.wz_classifier.batch estimate --config $C $M --mode batch \
    --sample 10000 $W
python -m enrichment.wz_classifier.batch run --config $C $M --mode batch \
    --sample 10000 $W --stage all --yes --budget-usd 20 --until-done --interval 300
```

**Runs before `wz-batch-2` are not resumed.** The whitespace fix bumped
`CLASSIFIER_VERSION` to `wz-batch-2`, and `--max-output-tokens 2048` differs
from the default 4096, so the commands above start a new run and judge every
document of the sample again: verdicts are reused only within one run. The
retrieval cache is shared, so nothing is embedded twice, and the crawl cache
holds the documents already. `compare OLD_RUN NEW_RUN` shows what the fix
changed on the documents both judged.

**What a pilot creates in the database:** no tables (the app's migrations
create them; the command line refuses a database whose WZ tables are older
than the code), `site_crawl_cache` rows for the
sample, one `wz_runs` row, `wz_site_results` / `wz_site_codes` per judged
website, `wz_retrieval_cache` rows, and the batch job rows. `companies` is
never written by a run; `publish` writes the contacts of a `--contacts` run
(empty fields only); `wz_site_current` only changes on `publish`.

**The report** covers the run's last sample, drawn again from its notes, so
sites that came back dead or empty from the crawl are listed too, but only
when that draw is provably the run's own: its digest matches the one the run
recorded (notes from before digests: it contains every website the run
worked on). The same seed and weights draw other websites once companies
join or leave the scope. Then the report covers the websites the run worked
on (a verdict or a batch request, answered or not) and prints a WARNING
saying why. It shows: crawl status breakdown, outcome
counts, share with two or more codes, retriever agreement, self-confidence,
combined-confidence quantiles, languages, the most frequent primary codes,
errors, a per-part table and the cost. The CSV has one row per website
(company names, scope parts, crawl status, outcome, primary code and title,
secondary codes and titles, self and combined confidence, evidence,
reasoning (runs before 2026-10-11 only), language, error) and is written for German Excel: UTF-8 with BOM,
`;` separated, decimal comma; a cell starting with `=`, `+`, `-` or `@` gets
a leading apostrophe, because evidence quotes come from scraped websites.

**The export** is one transaction that creates the WZ tables when missing
(migration 014's statements, skipped when everything exists), upserts the
run by `config_key` (ids differ between databases and are resolved inside
the script), upserts coded and refused verdicts and replaces their codes,
optionally upserts the crawl cache rows (a newer target row is kept), and
recomputes `wz_site_current` for the run's websites with
`WzStore.wz_recompute_sql` under the same advisory lock the app
takes. Every literal is rendered by psycopg2. Applying it twice changes
nothing. "Newest published run" is the highest run id on the target, so
apply exports in the order their runs were created.

What applying changes on the target: the run's coded and refused verdicts
overwrite the same run's verdicts for those websites (errors and other runs'
verdicts stay); their codes are replaced whole; the run's status, counters
and notes are refreshed from the source; and the pointers of the run's
websites are recomputed, so if the run is published the companies of those
websites show its codes. The run's `published` flag travels with the first
apply only. After that it belongs to the target: a run unpublished there
stays unpublished when the same or a newer script is applied again; publish
it there with `publish ID --db-name ...`. `companies` is never written by
the script; for a run with contacts, `publish` or `contacts ID` on the target
applies the contacts there.

## Measured in the research

The facts below come from the research's eval tooling; the tools, the
reference labels and the runs are in `research/wz2025/` (`METHODOLOGY.md`,
`FINDINGS.md`).

### The secondary codes cost more than they return

*Superseded on 2026-10-12 for sites with several explicit businesses: the
prompt now codes each one (up to three secondary codes), measured on the
multi-activity set in `data/wz2025/eval/README.md` (41 % -> 57 % found,
primary accuracy unchanged within noise). The analysis below is the
research-branch measurement on the 60-document reference pack.*

The classifier is specified to return *every* applicable WZ code, so the
headline number is a macro-averaged set score (precision, recall, F1 per
document), not top-1 accuracy. Two references were scored: **majority** — codes
strictly more than half the answering annotator sessions named — and
**union** — every code any session named. Measured on the 60-document
reference pack:

| reference | primary only | primary + secondary | paired delta |
|---|---|---|---|
| majority (n=56) | F1 **78.6 %** | 74.9 % | **−3.6 pts** [−6.8, −1.0] |
| union (n=60) | F1 **76.7 %** | 74.9 % | −1.7 pts [−5.1, +1.6] |

**The delta is paired on purpose.** The two variants' own intervals overlap
almost completely ([0.690, 0.881] against [0.652, 0.845]), and reading them
side by side would report "no difference". The same documents are scored both
ways, so the pairing removes the between-document variance that swamps the
effect — and against the majority reference the interval then excludes zero.

The mechanism is visible in the counts. Of **13** secondary codes the pipeline
emitted, **4** were accepted by any of the four annotators; recall rises by
about one point while precision falls seven. Document by document, the
secondaries helped 1 and hurt 7. Of the 17 reference secondary codes, 4 were
caught by a predicted secondary, 5 were covered by the predicted *primary* (the
two sides disagreeing about which activity leads, not the multi-label mechanism
working) and 8 were missed entirely.

**Multi-label is real but rare, and rarer still where readers agree.** Some
annotator named a secondary on 18.3 % of documents; a majority agreed on one on
13.3 %. At this sample size roughly eight documents carry the entire signal,
which is why the pilot is sized in the hundreds and not in dozens.

### The pilot pool had to be crawled before it could be sampled

The research measured on association members and on OSM rows that carry a
contact name — the rows a campaign can personalise. The constraint met a cache
that had barely been filled:

| | before | after |
|---|---|---|
| `site_crawl_cache` rows | 1,815 | 2,315 |
| eligible, `status = ok` | **116** | **618** |

Of the 32,882 eligible websites in that (dev) database, 32,754 had never been
crawled. The research crawler fetched 522 of them at 2.0–2.3 sites/s, 96 %
usable, under four minutes, no API cost. Two lessons from it carry over to any
batch run here:

* **Fetching is parallel; storing is not.** Two threads storing at once on the
  shared connection could interleave transactions, and one's `rollback` could
  discard the other's insert. So `upsert_site_crawl` takes the write lock, and
  `test_wz_storage.py` reproduces the lost rows without it; the research pool
  stored from the main thread only.
* **A queue is drawn at random, not taken off the top.** The eligible websites
  sort alphabetically into an almost pure head of association domains
  (association acronyms starting with `a`, `b`, …). A SQL `LIMIT` would have built a
  corpus of Verbände; a seeded sample from the whole queue does not.
