# Architecture

A PyQt6 desktop app on PostgreSQL. This page is the overview; each folder's
README has the classes and the details.

## Layers

```mermaid
flowchart TD
    ui["ui<br/>windows, tabs, widgets"]
    controllers["controllers<br/>campaign lifecycle, scheduling, stats"]
    workers["workers<br/>QThread workers: sending, enrichment, reply checks"]
    enrichment["enrichment<br/>site crawling, extraction, WZ classifier"]
    discovery["discovery<br/>LLM market research"]
    validators["validators<br/>pure checks on one company row"]
    database["database<br/>Database, repositories, filter engine"]
    shared["shared<br/>settings, LLM client, mail senders, i18n, paths"]

    ui --> controllers --> workers
    workers --> enrichment
    workers --> discovery
    enrichment --> validators
    discovery --> validators
    validators --> database --> shared
```

A package imports only the layers below it (an arrow means "may import", and
it holds transitively). [import-linter](https://github.com/seddonym/import-linter)
checks three contracts on every `mise run check`, defined in `pyproject.toml`
under `[tool.importlinter]`:

1. **App layers:** `ui → controllers → workers → enrichment | discovery →
   validators → database → shared`. `enrichment` and `discovery` share a
   layer and never import each other.
2. **The bottom layers do not read the app config:** `database` and `shared`
   never import `config_manager`. File locations come from `shared/paths.py`.
3. **The app does not import its tooling:** no app package imports `main`,
   `eval`, `research`, `scripts` or `test`.

The contracts have no `ignore_imports` and no baseline; a violation is fixed by
moving code to the layer it belongs to. One rule import-linter cannot see
(the UI may import lower layers, but never calls a repository or runs SQL) is
held by an AST test, `test/test_ui_db_boundary.py`.

## Packages

| Package | What lives there | README |
|---|---|---|
| `ui/` | `MainWindow` (tabs, signal routing), one file per tab in `ui/tabs/`, the DB Tools window (OSM import, AI enrichment, discovery, email import), the setup wizard | [ui](../ui/README.md) |
| `controllers/` | Campaign start and orchestration, the session registry (one campaign per profile), scheduling of campaigns and follow-ups, dashboard stats, the SES account watch, the WZ service process | [controllers](../controllers/README.md) |
| `workers/` | `EmailWorker`, follow-up and reply-check workers, enrichment workers (interactive and night batch), OSM import, PDF letters, template engine | [workers](../workers/README.md) |
| `enrichment/` | Impressum, managing-director and email extraction, contact-form analysis, the site extractor, the WZ 2025 classifier | [enrichment](../enrichment/README.md), [site_extractor](../enrichment/site_extractor/README.md), [wz_classifier](../enrichment/wz_classifier/README.md) |
| `discovery/` | Supplier search on the open web (LLM with Google Search), deterministic pre-filter and liveness check | [discovery](../discovery/README.md) |
| `validators/` | Website presence, junk websites, country and postal-code checks | [validators](../validators/README.md) |
| `database/` | `Database`, the repositories, per-profile tables, the in-memory campaign filter engine, WZ storage, migrations on start | [database](../database/README.md), [repositories](../database/repositories/README.md), [wz](../database/wz/README.md) |
| `shared/` | Typed settings, the LLM client, SMTP and SES senders, profiles, i18n, paths, the WZ taxonomy | [shared](../shared/README.md), [llm](../shared/llm/README.md) |
| `migrations/` | Alembic revisions | [migrations](../migrations/README.md) |
| `prompts/` | Every prompt the app sends, one file each | [prompts](../prompts/README.md) |
| `translations/` | `en.json`, `de.json` | see i18n below |
| `test/` | The pytest suite | [test](../test/README.md) |
| `research/`, `eval/` | WZ 2025 research and the site-extractor evaluation; outside the app's import graph | [research/wz2025](../research/wz2025/README.md), [eval](../eval/README.md) |

`main.py` starts the app: settings backup, config load, translations, the main
window. `config_manager.py` loads and saves `config.json`.

## Threading

- Long tasks run in `QThread` workers in `workers/`. A worker talks to the UI
  **only through Qt signals**; it never touches a widget. UI files hold no
  business logic.
- A worker must not define a signal named `finished` (it would shadow
  `QThread.finished`). Owners release a worker with
  `workers.worker_base.wait_and_release()` only after the thread has stopped.
- A database connection is not shared across threads. A worker opens its own:
  `WorkerBase.open_own_db()` returns a connected `Database` or raises
  `OwnConnectionError`, and the worker stops before any query.
- Stop and Pause reach every wait: sleeps are interruptible, and the LLM
  client's `Gate` raises on Stop inside a retry wait.
- Settings are changed only in the GUI thread; worker threads may read them
  meanwhile (see Configuration).

## Database

- **PostgreSQL only.** `database.connection.Database` owns the connection,
  a write lock and the transaction helpers. It exposes one repository per
  domain: `db.companies`, `db.sending`, `db.sent_log`, `db.forms`,
  `db.scheduled`, `db.followups`, `db.enrichment`, `db.filter_data`,
  `db.discovery`, `db.site_crawl`, `db.stats`, `db.profile_tables`. WZ storage
  is separate: callers build `WzStore(db)` from `database/wz/`.
- **SQL lives only in `database/`.** A new query is a method on the repository
  of its domain. SQL is plain psycopg2; SQLAlchemy is used only as Alembic's
  engine.
- **Schema.** An empty database gets `database/schema/baseline.sql` (a schema
  dump) through the first Alembic revision. On every start and reconnect,
  `database.migrate.connect_migrated()` applies pending revisions in one
  transaction under an advisory lock, so two PCs on one database do not
  migrate at the same time. Revisions are hand-written, idempotent SQL and
  never drop anything.
- **Per-profile tables.** Each sender profile has its own
  `emails_sent_<uuid>` and `contact_forms_sent_<uuid>` tables, named after the
  profile's stable UUID, so renaming a profile renames no table, and a
  campaign excludes only the firms its own profile has contacted.
  `database/profile_tables.py` is the only place that builds these names and
  their DDL.
- **Campaign filters** run in memory (`database/filter_engine.py`) over a
  columnar snapshot of the companies, with the sent history read off the GUI
  thread.

## LLM client

All AI calls go through `shared/llm/`
([README](../shared/llm/README.md)):

- **Providers.** Adapters for Gemini (`google-genai`), OpenAI and Anthropic
  Claude. Each classifies failures from the provider's error structure into
  one set of kinds (minute limit, daily quota, spend cap, rejected key,
  missing model, server, timeout, refusal, truncation, …).
- **Failover.** The user keeps an ordered list of entries (provider + key +
  model). Entry 1 always runs; a limit or outage moves the call to the next
  entry, and the client goes back to entry 1 once it is free. The retry loop
  runs on `tenacity`. When no entry can answer, the caller pauses (campaign)
  or stops (enrichment) and names the time the first entry is back.
  Discovery, embeddings and the batch jobs use only the Gemini entries.
- **Privacy filter.** `shared/llm/pii.py` replaces names, email addresses,
  phone numbers and IBANs in the values of a prompt with placeholders before
  the request, and restores them in the answer. `pii=` is a required argument
  of every call: each call site names its policy. The prompt template is
  never filtered. With the filter on and its spaCy model unavailable, nothing
  is sent (fail-closed). The WZ classifier, which reads only public company
  websites, calls Gemini directly.
- **Prompts** are files in `prompts/`, never strings in code. A provider can
  get its own version in `prompts/openai/` or `prompts/claude/`; otherwise
  the common file is used. Model names come from the settings.

## Campaign send flow

```mermaid
sequenceDiagram
    participant UI as SendingTab (GUI thread)
    participant L as CampaignLauncher / CampaignOrchestrator
    participant W as EmailWorker (QThread)
    participant LLM as shared/llm client + privacy filter
    participant M as shared/mail_sender (SMTP or SES)
    participant DB as Database (worker's own connection)

    UI->>L: start campaign (profile, filtered company list)
    L->>L: prepare content in a background thread
    L->>W: create worker, connect signals, start
    loop each company
        W->>LLM: paragraph about the firm's website (page text filtered)
        LLM-->>W: text, placeholders restored
        W->>W: check the text (workers/paragraph_check.py), else send without it
        W->>W: compose mail: templates, signature, PDF letters (DIN 5008)
        W->>M: hand over (retries only when nothing can have arrived)
        M-->>W: delivered / failed / may have arrived / left sendable
        W->>DB: record outside the retry loop (journal file if the DB is gone)
        W-->>UI: email_sent / email_failed / progress (signals)
        opt contact forms on and mail delivered
            W->>W: fill the firm's contact form in a parallel thread
        end
        W->>W: wait the configured delay (interruptible)
    end
    W-->>UI: finished_stats
```

A run pauses instead of failing firm after firm when the cause is not the
firm: mail server unreachable, login refused, throttling, three unknown
outcomes in a row, or no AI entry left. On Resume it continues with the same
firm. Before a follow-up, an IMAP reply check runs; if it cannot complete,
no follow-up is sent.

## i18n

- Every user-visible string goes through `shared/i18n.py`; the texts live in
  `translations/en.json` and `translations/de.json`.
- Code names a key through generated constants: `tr(K.dashboard.title)`, never
  a string. `scripts/gen_i18n_keys.py` builds `shared/i18n_keys.py` from
  `en.json`, so a missing key is an `AttributeError` and a type-checker error
  instead of a raw key on screen.
- `test/test_translations.py` fails when the generated module is stale, a key
  is missing from one language, or a key is unused.

## Configuration

- `shared/app_config.py` declares every setting with its type and default:
  pydantic models, one per section of `config.json`. A broken file gives a
  clear error at load time.
- The running app has one `ConfigManager`; `config.settings` is the one live
  object. Code reads a setting where it uses it
  (`config.settings.smtp.port`) and never keeps a copy of a value that must
  stay live.
- Settings are changed in the GUI thread: assign the attribute (the type is
  checked), then `save_settings(parent, config)`, which reports a failed save.
- Only `config_manager.py` and `shared/backup_manager.py` open `config.json`
  (`test/test_config_file_access.py`). The app takes a settings backup on
  every start.
- Sender profiles (templates, signature, letterhead, mail account) live in
  per-profile folders managed by `shared/profile_manager.py`.
