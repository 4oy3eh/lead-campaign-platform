# Lead Campaign Platform

[![check](https://github.com/4oy3eh/lead-campaign-platform/actions/workflows/check.yml/badge.svg)](https://github.com/4oy3eh/lead-campaign-platform/actions/workflows/check.yml)

A desktop app for B2B lead campaigns: it finds companies, enriches them from
their websites, classifies their industry, and sends personalised emails, PDF
letters and contact-form messages, with follow-ups and reply tracking.

Python 3.11, PyQt6 and PostgreSQL. AI tasks run on Gemini, OpenAI or Claude
behind one client with failover and a GDPR privacy filter.

![Dashboard with today's sending statistics across all sender profiles](docs/images/dashboard.png)

## What it does

- **Lead sources.** Import companies from OpenStreetMap (by postal code or for
  a whole country), from bought address lists, or find suppliers on the open
  web with an LLM and Google Search (`discovery/`).
- **Enrichment.** Crawl each company website and extract the managing
  director, email addresses, the contact form and the legal notice (Impressum).
  Validators drop directories, aggregators and big-chain sites
  (`enrichment/`, `validators/`).
- **Industry classification.** Assign each company its official German
  industry code (WZ 2025, 983 subclasses) from its website: embedding
  retrieval plus an LLM judge, interactive or through the Gemini Batch API
  (`enrichment/wz_classifier/`).
- **Campaigns.** Per sender profile: templates, signature, PDF letterhead,
  SMTP or Amazon SES account, target industries. Each email gets an
  AI-written paragraph about the recipient's own website and an attached PDF
  letter (DIN 5008 layout); a contact form can be filled after a delivered
  mail. Campaigns can be scheduled and run in parallel for different profiles.
- **Follow-ups and replies.** An IMAP check finds replies and bounces, then a
  threaded follow-up goes to those who did not answer.
- **Safety switches.** Test Mode (on by default) sends every mail to one test
  address. A watch over the Amazon SES account stops all sending on an AWS
  pause, a used-up quota or a hard-bounce rate of 4 %.

![Email campaign tab for a sender profile with its WZ 2025 target industries](docs/images/campaign.png)

![WZ 2025 industry tree with company counts per code and the profiles that target it](docs/images/wz-tree.png)

## Results in production

In production, roughly August–November 2026:

- more than **500,000 emails** sent with the app;
- a reply rate of **3–4 %**, where a reply is a written answer or a booked
  meeting and auto-replies do not count;
- up to **23 %** in segments where the campaign opened with the follow-up
  message instead of the first mail.

Replies are found by the app's IMAP check, which skips auto-replies (RFC 3834
headers and out-of-office subjects) and bounces
([`workers/reply_scanner.py`](workers/reply_scanner.py)).

## Hard problems solved

### Industry classification from a website (WZ 2025)

The German classification of economic activities has 983 leaf codes, and the
2025 edition reuses many 2008 code numbers with a different meaning. The app
classifies a company from nothing but its website:

1. A crawler turns the site into one compact document (home, services, about
   and Impressum pages; at most 12,000 characters).
2. Retrieval embeds it and takes the top candidates from an index of the
   983 official code descriptions, each mixed with four synthetic example
   texts per code.
3. A judge model reads the document and the candidates and picks one primary
   code and up to three secondary codes, with constrained (JSON-schema)
   decoding.

How it was measured ([`research/wz2025/`](research/wz2025/README.md)):

- A reference set of 400 real company websites (397 scored): two independent
  LLM readers (Claude) per site, a blind third reader on the 56 disputes,
  and the operator on the 6 the vote could not settle, checked against the
  live sites. Tuning used one half of the set, measurement the other.
- The shipped setup (gemini-3.1-flash-lite, prompt V4, the snippet index)
  finds the exact 5-level subclass for **74.2 %** of the held-out sites and
  the right top-level section for **88.1 %**, at about **$1,320 per 1.9
  million sites** at batch prices. A cheaper profile reaches 68.0 % for
  about $545.
- The example texts raised "the reference code is among the 10 candidates"
  from 88 % to 95 % on the tuning half.
- The whole prompt and retrieval lab ran under a budget cap of $60; it spent
  $34.83.
- The catalog is built from the official source and checked against two
  independent publications; the build refuses anything but WZ 2025, so a
  2008 code cannot slip in ([`data/wz2025/`](data/wz2025/README.md)).

These figures were measured on the private real sets. The repository keeps
the labels with pseudonymized domains and no site text; the evaluation sets
it ships are synthetic stand-ins.

### How quality is measured

| Practice | How |
|---|---|
| Reference set | 400 real company sites: two independent LLM readers, a blind third reader on disputes, a person on the cases the vote leaves open |
| Held-out split | Two fixed halves by a hash of the site URL; prompts are tuned on one and measured on the other |
| Model choice | Judge models compared on the same retrieved candidates, with 95 % bootstrap intervals, paired tests and the judge's price per 1,000 sites |
| Cost | A ledger of every paid lab run under a hard budget cap |
| Privacy filter | The test suite fails when recall on a synthetic German fixture drops below 99 % for email addresses, 97 % for phone numbers, 90 % for names or 100 % for IBANs |

The first four rows are the WZ classifier
([`research/wz2025/`](research/wz2025/README.md),
[findings](research/wz2025/FINDINGS.md)). For the site extractor,
[`eval/`](eval/README.md) is the toolkit for the same kind of measurement:
blind stratified sampling, labelling sheets, an LLM judge that can be checked
against hand labels with Cohen's kappa, bootstrap intervals, and a simulator
for threshold changes.

### What the measurements decided

For the WZ classifier:

- **Model.** Four Gemini models judged the same candidates. gemini-2.5-flash
  was the most accurate, but only with thinking switched off: by default,
  thinking took 75 % of the cost and 10 % of the answers were cut off. The app
  ships gemini-3.1-flash-lite: with its final prompt it came within noise of
  2.5-flash (73.3 % against 74.6 %) at a lower price.
- **Retrieval.** Four synthetic example texts per code raised held-out
  accuracy from 70.1 % to 74.2 % (18 sites gained, 10 lost) at no cost per
  document. HyDE, a local reranker, local embedding models and BM25 on top of
  the example texts did not help, so none of them is in the default setup.
- **Invented codes.** The judge's answer schema lists only the retrieved
  candidates and a "no code" answer, so the model cannot return a code that
  does not exist.

Details: [`research/wz2025/FINDINGS.md`](research/wz2025/FINDINGS.md).

### A GDPR privacy filter in front of the LLM

Every request through the app's LLM client passes a personal-data filter
([`shared/llm/pii.py`](shared/llm/README.md)): names (presidio with a German
spaCy model), email addresses (also written as `name (at) firm punkt de`),
phone numbers and IBANs become placeholders such as `[PERSON_1]`, and the
answer gets the originals back in memory.

- Every call site must name a policy: full text, full HTML (attributes,
  scripts and `mailto:` links too), minimal (only phone numbers and IBANs, for
  managing-director extraction), or none.
- Only the page text is filtered, never the prompt template; the recipient
  firm's own name is kept.
- Fail-closed: when the filter is on and its model cannot load, nothing goes
  to an AI provider. The campaign pauses and the enrichment stops.
- The night batch filters each request before it is written to the upload
  file, and keeps no placeholder mapping on disk.
- Scope: every campaign and enrichment call. The WZ classifier, which reads
  only public company websites, and the offline research scripts run without
  it.

### Website text is untrusted

Website text is treated as untrusted: before an AI answer is used, code
checks it. An AI paragraph with a link or domain that is not the firm's own,
an email address, a phone number, an IBAN or markup is never sent; the mail
goes out without it ([`workers/paragraph_check.py`](workers/paragraph_check.py)).
A firm's email is kept to one address, and contact forms are only looked for
and filled in on the firm's own site. These checks limit what a manipulated
answer can do; they do not guarantee that a model cannot be misled.

### Nothing is sent twice

A mail or form is sent again only when it is certain that nothing arrived.

- A server that accepted the text and then failed on QUIT counts as sent.
- A connection lost after the text began, or an SES call without an answer,
  is recorded as failed with a "may have arrived" note and never retried
  automatically. Three such outcomes in a row pause the campaign.
- The record of a delivered mail is written outside the retry loop. If the
  database is gone, the record goes to a local journal instead of being lost.
- A contact form is submitted at most once per firm, and never to a firm that
  is blocked, answered, bounced or was only mailed at the test address.
- An outage (server unreachable, login refused, untrusted certificate,
  STARTTLS or AUTH no longer offered, throttling) pauses the campaign instead
  of burning through the list.

The decision code behind this was mutation-tested (see below).

### LLM failover across providers

AI calls go through one client ([`shared/llm/`](shared/llm/README.md)) with an
ordered list of entries: provider (Gemini, OpenAI, Claude), API key and model.

- Entry 1 always runs. A rate limit, daily quota, spend cap, rejected key,
  missing model or outage moves the call to the next entry, and the client
  returns to entry 1 once it is free again.
- Each failure is classified from the provider's own error structure, never
  from its message text.
- Retries are bounded; Stop and Pause are honoured inside every wait.
- A campaign pauses only when no entry can answer, and names the time the
  first one is back.
- Each provider can have its own prompt file; the JSON answer schema is
  translated per provider.

## Other countries and industries

Within Germany, a campaign can target any industry: a profile's target is a
set of WZ 2025 codes. For another country, most of the pipeline is
country-neutral, but several parts are German and would have to be replaced:

| Country-neutral | German, to replace for another market |
|---|---|
| OpenStreetMap import (any ISO country code), web discovery, crawling | The WZ 2025 taxonomy, its embedding index and reference sets (the US would need NAICS, Brazil CNAE, plus a new labelled set to measure accuracy) |
| The LLM client, failover and the privacy-filter mechanism | The prompts, written in German; the privacy filter's German spaCy model and DE/AT/CH phone patterns |
| Sending (SMTP, SES), send-once rules, follow-ups, reply tracking | Mail and letter templates; the DIN 5008 letter layout |
| Campaign filters, scheduling, per-profile isolation | Contact and managing-director extraction built around the German Impressum page; German postal-code validation; the `de-DE` browser locale |

The AI paragraph in the email can already be written in another language (a
language-override prompt), and the UI has English and German.

## How it is developed

The app grows in phases, each with its own goal: new features, quality
gates, tests. One of these phases restructured the code into its current
architecture:

- PostgreSQL is the only database; the schema changes through Alembic
  migrations.
- The SQL lives in one repository per domain (`database/repositories/`).
- Layer contracts, checked by import-linter, keep imports pointing down; the
  UI reaches the database only through controllers.
- Settings are typed (pydantic models in `shared/app_config.py`).

Development runs with [Claude Code](https://claude.com/claude-code) under
rules kept in the repository: [`.claude/CLAUDE.md`](.claude/CLAUDE.md) for
the architecture, database and data-safety rules, a hook that runs ruff after
every edit of a Python file (`.claude/hooks/`), and skills for the database
layer, the LLM integration and PyQt6 threading (`.claude/skills/`). Every
change is its own branch and draft pull request, reviewed independently, and
merged by a person once `mise run check` passes. This repository is a
snapshot; the pull requests live in the private development repository.

### Quality gates

`mise run check` runs locally, in the pre-push hook (without coverage) and in
CI on every pull request:

| Gate | Tool |
|---|---|
| Lint | ruff |
| Layer contracts | import-linter: three contracts, no exceptions or baseline |
| Types | ty, on `controllers`, `database`, `discovery`, `shared`, `validators`, `workers`; the list only grows |
| Secrets | betterleaks, every allowlist entry with a reason |
| Dependencies | OSV-Scanner, also weekly in CI |
| Tests | pytest against a real PostgreSQL 17 (Docker locally, a service container in CI); any skip fails CI |
| Coverage | diff-cover: at least 90 % of the changed app lines |
| Time budgets | the privacy filter's wall-clock budgets run untraced in a separate pass |

Tool versions are pinned in [`mise.toml`](mise.toml), GitHub Actions by commit
SHA. Renovate proposes updates once a month, for releases at least 7 days old.

### Type checking

`ty` checks six packages; they are clean without a baseline, and the gate
keeps new diagnostics out. It caught a dependency used with the API of an
older major version and a letter-layout setting that the PDF library never
reads; both are fixed. `enrichment` and `ui` are next.

### Mutation testing

A one-off mutmut run over the code that decides whether a mail goes out,
whether it is recorded and which firms a campaign may contact (SES account
watch, SES and SMTP senders, the campaign filter engine, the send path of the
email worker): **3,262 mutants**. The tests killed **2,068** at first; 137 new
test functions raised that to **2,773**. Every mutant in decision code that
the tests can detect is now killed; the 467 that remain are log or error
text, reporting or equivalent mutants, each listed in the report.

The run also surfaced an edge case: an address with an umlaut domain, sent
through a server that offers SMTPUTF8, raised a `TypeError` inside Python's
`smtplib`. It is now handled, and ASCII mail is still sent byte for byte as
before. Details: [`docs/mutation_2026-12.md`](docs/mutation_2026-12.md).

## Architecture

```
ui → controllers → workers → enrichment | discovery → validators → database → shared
```

A package imports only the layers below it; `enrichment` and `discovery`
never import each other. Long tasks run in `QThread` workers that talk to the
UI only through Qt signals. SQL lives only in `database/` (repositories,
Alembic migrations), and every prompt is a file in `prompts/`.

Details, diagrams and the campaign send flow:
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

### Tech stack

| Area | Libraries and services |
|---|---|
| UI | PyQt6 |
| Data | PostgreSQL 17, psycopg2, Alembic, pydantic (settings) |
| AI | google-genai, openai, anthropic, tenacity; presidio-analyzer and spaCy for the privacy filter |
| Web | Playwright with playwright-stealth, httpx, selectolax, trafilatura, overpy (OpenStreetMap) |
| Mail and letters | smtplib, Amazon SES (boto3), IMAP, ReportLab, PyMuPDF |
| Tooling | mise, ruff, import-linter, ty, pytest, diff-cover, betterleaks, OSV-Scanner, hk, Renovate, GitHub Actions |

## Getting started

### Requirements

- [mise](https://mise.jdx.dev/) (installs the pinned Python 3.11 and tools)
- Docker, for the PostgreSQL server the tests use
- For the AI features: an API key for Gemini, OpenAI or Claude

### Run the app

```bash
mise install              # pinned Python and tools
mise run setup            # app and dev dependencies into .venv
mise run db-up            # PostgreSQL 17 on 127.0.0.1:55432 (Docker)
mise exec -- python -m playwright install chromium   # browser for crawling and forms
mise exec -- python main.py
```

On first start a setup wizard asks for the PostgreSQL connection, the mail
account and the campaign settings, and writes `config.json` (see
[`config_template.json`](config_template.json) and
[`CONFIG_GUIDE_EN.md`](CONFIG_GUIDE_EN.md)). An empty database gets its
schema on the first connect, and the app applies pending migrations on every
start.

The compose server is meant for tests and keeps its data in memory. To try
the app on it, create a database first:
`docker compose exec postgres createdb -U postgres leads`.

**Test Mode is on by default:** every mail and form goes to the one test
address set in Settings. The user manual is
[`USER_MANUAL_EN.md`](USER_MANUAL_EN.md).

### Tests and checks

```bash
mise run check        # every gate, as in CI
mise run test         # the test suite only (needs db-up)
hk install --mise     # git hooks: lint, secrets, contracts on commit; tests on push
```

The tests never read `config.json`; see [`test/README.md`](test/README.md).

### Building a Windows executable

`pyinstaller` is pinned in `requirements.txt`, and `shared/paths.py` resolves
files in a frozen onedir build: bundled resources from the extraction folder,
settings and data next to the executable. The repository has no spec file. A
build must bundle `prompts/`, `templates/`, `translations/`, `assets/`,
`data/`, `migrations/`, `database/schema/baseline.sql` and the spaCy model
`de_core_news_md`. A frozen build with the privacy filter has not been
verified yet.

## Data

The repository holds no customer data: no company lists, sent logs, profiles
or settings. Tests and fixtures use synthetic `.example` domains and invented
names. The research and evaluation sets are either synthetic stand-ins or
labels with pseudonymized domains and no website text; the real sets they
replace are kept privately.

## License

MIT, see [LICENSE](LICENSE).
