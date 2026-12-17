# Token counts and cost per model (2026-10-17)

Prompts: the 637 lab documents (golden + multi, dev + test) of `ret31_snip10`,
rebuilt exactly by `build_prompts.py` -> `prompts_ret31_snip10.jsonl`.

## Measured

| tokenizer | prompt / doc | vs Gemini | how |
|---|---|---|---|
| Gemini (3.1-flash-lite) | 4,883 | 1.00 | measured in the lab runs |
| OpenAI o200k (GPT-5.x, GPT-6 Luna) | 4,561 (+ ~320 JSON schema) | 0.934 (p10 0.923, p90 0.945) | `count_openai.py`, exact |
| Claude Haiku 5.5 (Opus-4.7 tokenizer) | **9,235** (+ ~434 JSON schema) | **1.889** (p10 1.819, p90 1.965) | `count_anthropic.py`, all 637, counted 2026-10-17 |
| Claude Haiku 4.5 (old tokenizer), sample of 20 | 1.48 × o200k | ~1.38 | spot check |

Prompt composition (o200k): template 1,306 (29 %) + **10 candidate descriptions
~2,250 (49 %)** + site text ~1,010 (22 %). Today only the first 66 template tokens
are a common prefix (`{candidate_count}` is on line 7), so prefix caching barely works.

## Cost of the full run, batch prices

| model | per 1k sites | 2.4 M | 1.9 M |
|---|---|---|---|
| Gemini 3.1 FL (today) | $0.69 | $1,663 | $1,316 |
| Gemini 3.1 FL + template cache | $0.54 | $1,285 | $1,017 |
| GPT-6 Luna, reasoning none | $0.27 | $648 | $513 |
| GPT-6 Luna, none + template cache | $0.20 | $473 | $374 |
| GPT-6 Luna, low (+~300 reasoning tokens) | $0.35 | $828 | $656 |
| Claude Haiku 5.5, low, measured tokens (0–300 thinking) | $0.54–0.61 | $1,285–1,465 | $1,017–1,160 |
| Claude Haiku 5.5, low + template cache | $0.40–0.47 | $957–1,137 | $758–900 |
| price level of 2.5-flash-lite (for reference) | $0.27 | $639 | $506 |

Template cache needs: variable placeholders moved below the static text and a
**fixed** response schema (today's schema carries a per-document enum of the
candidate codes, which changes the prefix on OpenAI/Claude). Validate the code
against the candidates in our code instead.

## To finish the Claude count

    pip install anthropic
    $env:ANTHROPIC_API_KEY="sk-ant-..."
    python research/wz2025/tokens/count_anthropic.py

~640 free calls, a few minutes; resumes if interrupted.

## Claude finding (2026-10-17)
German text costs **2.0× the o200k tokens** on Claude's current tokenizer, in
every part of the prompt (template 1.99, site text 2.08, candidates 2.00); the
old Haiku 4.5 tokenizer was 1.48×. At the same list price as GPT-6 Luna, Haiku
5.5 therefore costs about 2× per request. It is still cheaper than Gemini 3.1 FL
and has the highest index of the three (AA 29 at low).

## Whole pipeline per site (2026-10-17)

Scope of a production database (2026-09-21): 2,414,065 distinct non-junk websites;
2,301,783 (95 %) lack a CEO or an e-mail and get the contacts call. Roughly 79 %
crawl into a usable document (the lab's 1.9 M base).

Per site: embedding of the site document (~1,100 tokens, gemini-embedding-001,
2,048-token window) -> top 10 candidates -> judge -> contacts call (CEO, gender,
e-mail, address; ~1,240 + 110 tokens on 2.5-flash-lite, 82.8 % of known CEOs
found again on 474 sites).

| stage | today | cheapest candidate | quality candidate |
|---|---|---|---|
| embedding | gemini-001 interactive $398 (batch $199) | Qwen3-Embedding-8B, DeepInfra $0.01/M: ~$32 | same, if offered@k holds or rises |
| judge | 3.1 FL batch $1,673 | GPT-6 Luna none + cache $476 | Haiku 5.5 low + cache $963–1,144 |
| contacts | 2.5 FL batch $193 (3.1 FL: $547) | GPT-6 Luna batch ~$210 | Haiku 5.5 batch ~$418 |
| **total, 2.4 M sites** | **$2,264** ($2,618 if 2.5 FL retires) | **~$717** | **~$1,205–1,761** |

Google only, no model change (embedding batch + judge template cache): ~$1,685.
Multiply by ~0.79 for the crawlable share.

Embedding is the ceiling: the judge can only pick an offered code (golden
offered@10 = 95 % with snippets; 3.1 is right ~85 % when offered). Newer is not
automatically better: gemini-embedding-2 measured worse (85.4 % vs 87.2 %
top 10). A better retriever also cuts the judge bill, because the candidate
descriptions are 49 % of its prompt: same hit rate at k = 5–7 instead of 10.
Every swap above needs its lab measurement first (offered@k, golden/F1 on test,
the 474-site CEO check).
