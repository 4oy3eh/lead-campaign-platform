# discovery/ — AI Market Research

Finds suppliers of a product on the open web and hands them to the existing
enrichment and campaign machinery. Qt-free building blocks only; the QThread
that drives them is [`workers/discovery_worker.py`](../workers/discovery_worker.py).

## Pipeline

```
query + X
   │
   ├─ refine ────── LLM, ungrounded. Too broad? → bounce back to the user
   ├─ search ────── LLM + Google Search → [{name, url}], asks for >X
   ├─ prefilter ─── registrable domain → denylist → dedup     (pure, no network)
   ├─ liveness ──── HTTP probe per candidate                  (parallel)
   ├─ top-up ────── ONE extra round when fewer than X survived
   └─ save ──────── new rows tagged source='discovery:<slug>'
                    │
                    └─→ UnifiedEnrichmentWorker(filter_ids=[…])
                           └─→ review table → campaign hand-off
```

## Files

| File | Purpose |
|------|---------|
| `llm_client.py` | `DiscoveryLLM` protocol + `GeminiDiscoveryLLM`. Query refinement (ungrounded) and grounded supplier search through the process-wide LLM client (`shared/llm`): the Gemini entries in list order, `discovery.model`, the run's Stop in every wait (`Gate`). `AllEntriesOut`, `STALLED` and `STOPPED` end the run; any other failure of one call is a `DiscoveryLLMError`. Token accounting and the tolerant `parse_json_array` / `parse_json_object` parsers. |
| `candidate_filter.py` | `Candidate`, `FilterStats`, `normalize_domain`, `load_denylist`, `prefilter`, `check_liveness`. Everything deterministic — no model involved. |
| `denylist.json` | Registrable domains that are never a supplier homepage: comparison portals, directories, marketplaces, social networks, review sites, news. |

## Design notes

**Why Gemini with the Google Search tool, not a separate SERP API.** The whole
application runs its AI calls through one LLM client (`shared/llm`) with one
ordered entry list and one retry engine; discovery uses its Gemini entries. A
second provider would mean a second retry path, a second cost log and a second
key to configure. `llm_client.DiscoveryLLM` is a Protocol, so
adding another vendor later is one new class, not a refactor.

**A response schema silently kills grounding.** Measured against the live API,
because the docs do not cover the combination:

| config on a grounded call | web search | answer shape |
|---|---|---|
| `tools` only | yes | prose + fences |
| `tools` + `response_mime_type` | yes | clean JSON |
| `tools` + `response_schema` | **no** | clean JSON — from memory |

The third row is the trap: the call succeeds, the JSON is perfectly formed, and
nothing in the response says the web was never consulted. So the search sets
`response_mime_type='application/json'` and **no schema**, leaving field names
unpinned — the same prompt really does return `name` on one call and
`company_name` on the next, which is why `parse_json_array` accepts aliases and
why the prompt spells the two keys out. One repair retry covers the rest.

**Grounding is verified by prompt-token inflation, not by metadata.**
`grounding_metadata.web_search_queries` is populated on some models and empty on
others that demonstrably did retrieve. Retrieved pages are billed as prompt
tokens, so a prompt coming back several times larger than what was sent is
direct evidence (measured: 303 sent → 2800-4700 billed). When neither signal
fires, the run logs that the list may be stale rather than pretending it is fresh.

**Reasoning tokens dominate the bill.** A grounded search on a thinking model
burns ~5000 reasoning tokens against ~600 answer tokens, and they are billed as
output. `discovery.thinking_budget` (default 512) roughly halves cost and
latency with no measured quality loss. Note that a budget of exactly 0 is
rejected by the API on some models — "off" means "leave the default alone".

**Over-fetch plus one conditional top-up.** Requesting
`max(X + 5, ceil(X * 1.5))` absorbs the usual losses (dead domains,
aggregators, same-domain duplicates). A short batch has two very different
causes and only one deserves another call:

* *filtering* was the bottleneck — the model returned roughly what it was asked
  for and the filters ate into it. A top-up finds more real suppliers.
* *the market* was the bottleneck — the model returned well under what it was
  asked for because that is all there is. Germany has exactly four mobile
  network operators; asking for "one more" then pressures the model into
  inventing a fifth.

So the top-up only runs when the first round returned ≥75 % of what it asked
for. Otherwise the run says so and stops — a shorter list is the correct answer.

**`tldextract` is optional.** A machine whose dependencies have not been
refreshed must still work. Without the package a built-in multi-label
suffix list takes over: domains stay correct (never a bare `co.uk`), dedup just
loses precision on exotic suffixes. When present it is always constructed with
`suffix_list_urls=()` so it never fetches the public suffix list at runtime.

**Liveness goes through `shared/http_fetcher.py`, not plain `requests`.** That
fetcher retries WAF-blocked responses with browser headers and a Chrome TLS
fingerprint. Without it a large share of real companies behind Cloudflare would
be discarded as "dead".

**Rejected candidates are kept, not dropped.** Every candidate the model
returned lands in `discovery_candidates` with a status and a reason, so the
review list can explain where each one went instead of silently shrinking.

## Storage

Two tables (PostgreSQL only — see
[`../database/README.md`](../database/README.md)): `discovery_runs` and
`discovery_candidates`. **No column is added to `companies`** — one there would
ripple into `columnar_store.py`, `filter_engine.py` and the parity suite.
Discovered companies are tagged via `companies.source = 'discovery:<slug>'`,
where the slug comes from the *refined query*, so re-running the same product
search reuses one Source value instead of adding a new one to the campaign
filter's dropdown every time.

## Model choice

Discovery and enrichment pull in opposite directions, so they are configured
differently on purpose.

**`discovery.model` = `gemini-pro-latest` (alias).** A run is one or two calls,
so capability matters and cost does not. An alias also survives model
retirement — `gemini-2.5-pro` started answering
`404 … no longer available to new users` during development, and a pinned value
would have taken the feature down. `gemini-flash-latest` returned empty answers
on this prompt and is not a drop-in substitute.

**The Gemini entries' model = `gemini-3.1-flash-lite` (pinned, per entry of `llm.entries`).** Enrichment runs per
company across the whole database, so price per token dominates. 2.5
Flash-Lite was the cheapest model on offer ($0.10 in / $0.40 out per 1M) until
Google retired it; the default is now 3.1 Flash-Lite ($0.25 /
$1.50, half that in batch mode) and a saved 2.5 Flash-Lite is rewritten on
load. An alias is the wrong tool here: when Google repoints
`gemini-flash-lite-latest` at a newer tier the bill silently multiplies —
3.1 Flash-Lite is 2.5x/3.75x dearer, 3.5 Flash is 15x/22x. A pinned model that
gets retired fails loudly with a 404, which is far easier to notice and fix
than a quiet cost increase.

Rule of thumb: alias where a failure to keep up would break the feature, pin
where a silent price change would hurt.

## Tests

`test/test_discovery.py` — domain normalisation (with and without
`tldextract`, including multi-label public suffixes), the denylist, batch
dedup, over-fetch sizing, slug stability, and the JSON parsers against fenced /
prose-wrapped / malformed answers and the observed key aliases.

Live behaviour on `Wellpappe Verpackungshersteller Bayern`, X=12: 11 real
manufacturers, every URL alive, no aggregators, no duplicates; 1710 in / 444
out + 2336 reasoning tokens across 2 calls. On `Mobilfunk` the refinement step
bounced the query back with three concrete alternatives, and the refined search
returned exactly the four German network operators without padding to X.

## What refinement asks for

Three things make a query usable: the product, the suppliers' role in the value
chain, and the **country**.

Country is the right granularity, and refinement never goes below it. A
Bundesland, region or city is not asked for and never added — narrowing to a
region is what the campaign's PLZ and city filters are for, and they do it
against enriched addresses rather than against the model's guess. A region the
user typed themselves is kept, not stripped.

That matters because geography in the query is a soft steer, not a filter:
asking for Bavaria returned several national players with Bavarian plants but
headquarters elsewhere. Country-level scoping is what the search is actually
good at.

Refinement only intervenes when an answer would change the *market*, not merely
narrow it — `Mobilfunk` could mean network operators, hardware makers or
service providers, which have no overlap. It asks about one thing at a time.
