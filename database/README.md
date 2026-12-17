# database/ — Database Layer (PostgreSQL)

PostgreSQL is the only backend. `connection.Database` owns the connection,
its write lock and the transaction helpers, and exposes the core repositories
(`repositories/`, see its README) as attributes: `db.companies`, `db.sending`,
`db.sent_log`, `db.forms`, `db.scheduled`, `db.followups`, `db.enrichment`,
`db.filter_data`, `db.discovery`, `db.site_crawl`, `db.stats`,
`db.profile_tables`. WZ storage is its own package: callers build
`WzStore(db)` from `wz/`, and the core `Database` has no WZ attribute.
Callers type-hint against `Database` (there is no separate interface class);
tests pass `MagicMock(spec=Database)` or stand-ins that implement the methods
they need. **A new query is a method on the repository of its domain.** SQL
lives only in this package.

### Pending emails across profiles

`db.sending.get_pending_emails_all_profiles(profile_names)` returns the pending rows of many profiles in ONE `UNION ALL`, each tagged with its `profile_name`. **`profile_names` are profile UUIDs**, never display names — that is what the tables are named after. It serves the reply check (`workers/reply_check.py`): one IMAP mailbox serves every profile whose firm addresses forward into it, so a pass reads that mailbox once and needs all of their rows. Asking per profile would be one round trip *and* one `ensure_profile_tables` DDL check each — two statements per profile per pass; this is one statement, measured at 62 ms for close to a hundred profiles. Tables that do not exist are left out via one `pg_catalog.pg_tables` lookup, and a table without `first_sent_at` falls back to `sent_at` rather than failing the statement. It does NOT swallow errors: a reply check that silently reports "nothing pending" is how a firm that answered gets a followup anyway. `id` is unique only WITHIN a profile — see `ReplyMatcher.record_key`.

## Files

| File | Purpose |
|------|---------|
| `connection.py` | `Database` — one psycopg2 connection (one per thread), `write_lock`, `connect(quiet)` (a refusal's reason in `last_error`, on one line) / `disconnect` / `is_connected` / `probe` / `test_connection`, `transaction(lock_timeout, idle_timeout, advisory_lock)` (commit, or roll back on anything incl. `BaseException`; a lock wait past `lock_timeout` → `DatabaseBusyError`), `read(sql, params, dict_rows)` and `render_sql(template, params)` (a statement with its parameters quoted by `mogrify`, not run; the WZ export builds every literal with it). `conn` is the connection or None; `connection` is the same connection typed as present, and raises `NotConnectedError` when there is none. Repositories never cache it: a reconnect replaces it in place. An unknown attribute is an `AttributeError` |
| `repositories/` | The core repositories, one class per domain (`XRepository(db)`); see `repositories/README.md` |
| `profile_tables.py` | The only place for per-profile table names and DDL: `suffix(profile)`, `table_name(base, profile)`, `profile_table_ddl(profile)`, and `ProfileTables` (`db.profile_tables`): `ensure_profile_tables(profile_id)`, `get_all_profile_table_names(base)`, `drop_orphan_default_tables()` (startup cleanup of the pre-profile `*_default` tables) |
| `sql_filters.py` | Pure SQL building blocks shared by the queries: `CampaignFilter.geo_filters(_scalar)`, `plz_conditions`, `clip_col` / `unified_enrichment_update` (the AI enrichment write), `latest_mail_condition` and `FOLLOWUP_ORDER` (one followup per firm), `is_test_address` (a test address saved with a test campaign) and `normalize_company_fields` |
| `migrate.py` | `connect_migrated(db_config, script_location)` — the one way the app opens its main connection (start and Settings reconnect): probe, `upgrade`, connect, then the `sent_log` startup heal (`db.sent_log.ensure_sent_log()`; worker and script connections never run it); an unreachable server raises `DatabaseUnavailableError`, a lock wait that runs out during the upgrade `DatabaseBusyError` (nothing changed), another PC migrating for longer than `MIGRATION_LOCK_WAIT` its subclass `MigrationInProgressError`; every connection gets `connect_timeout` (`CONNECT_TIMEOUT`) unless the settings set one. `upgrade(db_config, script_location)` — brings the database to the newest Alembic revision of `../migrations/` under an advisory lock, in one transaction; leaves a database at an unknown (newer) revision alone with a warning. See `../migrations/README.md` |
| `schema/baseline.sql` | The base schema an empty database starts from (see below) |
| `filter_engine.py`, `columnar_store.py`, `store_snapshot.py`, `dedup_settings.py`, `filter_params.py`, `app_data_cache.py` | The in-memory campaign filter engine, its inputs and its session cache (organisation keys: `shared/org_key.py`) |
| `wz/` | WZ 2025 storage: `WzStore(db)` (every WZ query, split by sub-domain), `WZBusyError`, the named scopes (`wz/scope.py`) and the columnar code store (`wz/code_store.py`); see `wz/README.md`. The core `Database` has no WZ attribute |

## Per-Profile Table Architecture

Each sender profile (`profiles/<name>/`) has its own tracking tables. This ensures complete
isolation between firms: Firma A cannot see what Firma B sent, and campaign filters exclude
only companies already contacted by the currently active profile.

### Naming convention — UUID-based (stable)

```
emails_sent_<uuid_sanitised>
contact_forms_sent_<uuid_sanitised>
```

The stable UUID is stored in `profiles/<name>/profile.json` under `"id"`.
`profile_tables.suffix` sanitises it: `re.sub(r'[^a-z0-9]', '_', uuid.lower())`.
Using UUIDs means **renaming a profile never requires renaming DB tables**, and
two profiles with names that would sanitize identically cannot collide.

### Key methods

| Method | Description |
|--------|-------------|
| `db.profile_tables.ensure_profile_tables(profile_id)` | Creates `emails_sent_<uuid>` + `contact_forms_sent_<uuid>` in their current shape (idempotent; pass UUID, not display name); the only runtime DDL |
| `db.profile_tables.get_all_profile_table_names(base)` | The existing `<base>_*` tables, from `pg_catalog.pg_tables` |
| `profile_tables.table_name(base, profile)` | Returns `base_<safe>` when profile given, `base` otherwise (legacy fallback) |
| `db.forms.mark_form_result_atomic(...)` | Writes outcomes to per-profile `contact_forms_sent_<uuid>` |

### When tables are created

- **Startup** (`main.py`): iterates `profiles/` dir, calls `ensure_profile_tables` for each
- **Profile switch** (`main_window._switch_profile`): ensures tables for the new profile
- **Profile list change** (`main_window.on_profile_list_changed`): ensures tables for all profiles
- **DB reconnect** (`main_window.on_database_reconnect`): ensures tables after new connection

## sent_log — fast sent-history index (PostgreSQL only)

The per-profile tables stay the **source of truth**, but reading cross-profile
sent history from them takes a `UNION ALL` over 2 tables per profile. The
`sent_log` table mirrors every sent event so the FilterEngine's history loads
are one indexed `GROUP BY` regardless of how many profiles exist.
The backfill and the mirror helpers are `repositories/sent_log.py`
(`db.sent_log`); the history readers are `db.filter_data`, the dashboard
aggregate `db.stats`.

| Method | Description |
|--------|-------------|
| `db.sent_log.ensure_sent_log()` | Idempotent backfill from all sent tables (the table itself comes from the Alembic baseline revision); runs in `migrate.connect_migrated()`, on the app's main connection only; heals writes made by older app versions |
| `db.sent_log.mirror_upsert/_delete/_status(...)` | Savepoint-guarded mirroring inside each mutation's transaction — a mirror failure never loses the primary send record |
| `db.filter_data.load_sent_history(profile_id)` | Fast path: `GROUP BY` over `sent_log WHERE profile_key=…`; falls back to the legacy UNION when sent_log is unavailable |
| `db.filter_data.load_sent_history_all_profiles()` | Fast path: one `GROUP BY` over `sent_log` (base-table rows excluded for legacy parity); same fallback |
| `db.stats.get_cross_profile_dashboard_stats()` | All 4 dashboard aggregates (sent_today/total_sent/forms_sent/success_rate) from one `sent_log` scan; returns None → StatsController falls back to the `db.stats.*_all_profiles` UNIONs |

## Columnar store disk snapshot (fast cold start, PostgreSQL only)

`store_snapshot.py` caches the built `CompanyColumnStore` as
`<app_data>/cache/company_store.npz` and reuses it when the DB watermark
proves nothing changed: companies (count, MAX(id), MAX(updated_at) — a
server-side touch trigger from the Alembic baseline revision covers
writers on every PC) + the contact_forms ready set. Snapshot hit ≈ 0.5 s at
1M rows instead of streaming the whole companies table; any mismatch or
error falls back to a full build and rewrites the snapshot. Entry point:
`load_or_build_store(db, cache_dir)` — used by `AppDataCache.get_company_store()`.

| Method | Description |
|--------|-------------|
| `db.filter_data.get_store_watermark()` | Fingerprint tuple of everything the store reads; None → snapshot skipped |

**Rule:** every method that INSERTs/UPDATEs/DELETEs rows in `emails_sent_*` /
`contact_forms_sent_*` must mirror the change via the `db.sent_log.mirror_*`
helpers — see the enforcement suite `test/test_sent_log.py`.

**Exception:** `delete_sends_to_recipient()` deletes its `sent_log` rows with a plain
statement in the same transaction instead of `mirror_delete`. The helper's
"never raise" contract is right for the send path (the mail already left the wire)
but wrong for a maintenance delete: a silently skipped mirror row would keep the
company blocked, and the backfill only upserts, so nothing would ever heal it.

## Lead mode (`email_only`)

A profile either writes to companies it has looked at on the web, or it just
mails e-mail addresses (`shared/lead_mode.py`). The second mode reaches the
selection as one flag, `require_website`: `EngineParams.require_website` ->
`BaseEmailRule` (`filter_engine.py`), the path the Load button and the company
counter use. **Its cache key is `(require_website,)`**, so after a mode switch
`recompute_all` never serves the other mode's mask from cache: the screen
follows the mode at once.

The junk-website exclusion stays in **both** modes: dropping the *requirement*
is not the same as trusting a domain already judged an aggregator, whose
mailbox is not the company's. Companies with no website are never flagged
junk, so nothing is lost by it.

The forms path still requires a website unconditionally — a contact form is a
page on that website.

The filter engine reads the same columns through `build_store_from_db`, so
the mode works there as well.

## Common Interface

Every name below is reached through its repository on a connected `db`
(`database.connection.Database`); the WZ methods are on `WzStore(db)` (see
the WZ section further down).

```python
# Contact-form campaign selection (db.forms)
db.forms.get_companies_for_forms_sender(limit, profile_name=None)
db.forms.get_companies_for_forms_start(limit, profile_name=None)

# Unified enrichment (db.enrichment)
db.enrichment.get_companies_for_unified_enrichment(limit, filter_countries, filter_industry_tags,
                                                   overwrite, recheck_days)
db.enrichment.update_companies_unified_enrichment(items)
                                  # many (website, data) pairs, same rules, one transaction
db.enrichment.update_company_unified_enrichment(website, data, overwrite_contacts=False)
                                  # industry_ai_*/impressum_url always overwrite;
                                  # impressum email overrides stale email for source='osm',
                                  # fill-if-empty for other sources;
                                  # ceo_name/ceo_gender fill-if-empty unless
                                  # overwrite_contacts=True (re-validation run, forces all)
db.enrichment.mark_unified_checked(website)
                                  # stamp unified_checked_at = now (cooldown for re-runs)
db.enrichment.save_company_final_url(website, final_url)   # store post-redirect domain
db.companies.update_company_name_from_impressum(company_id, name, website_variants)
                                  # id-scoped rename; the safety gate lives IN the WHERE
                                  # clause (source LIKE 'osm%' AND sole owner of its
                                  # website), so no caller can widen it. Never routed
                                  # through update_company_unified_enrichment, whose
                                  # WHERE website = %s would rename every row on the site
db.forms.upsert_contact_form_for_website(website, data)    # write to contact_forms table

# E-mail lead import (db.companies — DB Tools -> Import (E-Mails))
db.companies.find_existing_companies(hosts, emails) -> (by_host, by_email)
                                  # duplicate check before anything is scraped;
                                  # matches on the bare host (scheme and www.
                                  # stripped on BOTH sides, path dropped), which
                                  # costs a full scan and is worth it: an index-
                                  # friendly comparison would miss exactly the
                                  # spelling differences this is for. The domain
                                  # side of the same check is the indexed
                                  # db.companies.find_companies_by_domains()
db.companies.insert_email_lead(fields) -> id
                                  # one finished lead, written once the scrape
                                  # produced a company name — never a
                                  # placeholder. Keys limited to IMPORT_COLUMNS
                                  # (which also covers industry_ai_*,
                                  # impressum_url, final_url), name+source
                                  # required, and unified_checked_at stamped:
                                  # the scrape that filled these fields WAS a
                                  # unified enrichment pass, so the next
                                  # enrichment run must not fetch the site again
db.companies.delete_imported_companies(ids) -> (deleted, kept)
                                  # undo of an import; a company a mail already
                                  # references cannot go and is reported as kept
db.companies.get_company_sources(ids) -> {id: source}
                                  # current source of the companies an e-mail
                                  # import found already in the DB
db.companies.replace_company_sources([(id, old, new)]) -> [ids]
                                  # set source per company, only where it still
                                  # equals `old` (guard in the WHERE clause), so
                                  # neither the re-labelling nor its undo can
                                  # overwrite a source changed in between.
                                  # Returns the ids actually changed

# Email tracking (db.sending)
# emails_sent has a pdf_count column (0/1/2, default 2) recording how many PDF
# letters the email carried, so the followup re-attaches exactly the same set.
# It also has first_sent_at: the day email_1 went out. mark_followup_sent moves
# sent_at to the followup's time, and workers/reply_scanner.py searches the
# mailbox from first_sent_at — without it a reply that arrived before the
# followup could never be found again. Per-profile tables get it from
# db.profile_tables (_ensure_first_sent_at, on first use), the base table
# from the Alembic baseline revision.
db.sending.mark_email_sent(company_id, ..., pdf_count=2, profile_name=None,
                           provider_message_id=None)
                                  # stamps first_sent_at = NOW()
                                  # provider_message_id: the id Amazon SES
                                  #   assigned. NOT smtp_message_id - SES
                                  #   overwrites that header with its own
                                  #   value and keys every bounce and
                                  #   complaint event on this instead, so
                                  #   without it a send can never be
                                  #   reconciled with the report that it
                                  #   bounced. NULL on the SMTP path, where
                                  #   our own Message-ID is what went out.
                                  #   (migration 013).
db.sending.update_email_status(id, status, ..., profile_name=None)
db.sending.mark_followup_sent(company_id, ..., profile_name=None, email_sent_id=None)
                                  # updates exactly that row, only while it is sent_1;
                                  # a row answered meanwhile keeps its status (no phantom sent_2);
                                  # keeps first_sent_at, moves sent_at to now
db.sending.get_pending_emails(profile_name=None)
                                  # sent_1/sent_2 rows with a Message-ID, incl. first_sent_at —
                                  # the input of every reply check
db.sending.get_email_status(email_sent_id, profile_name=None) -> str | None
                                  # pre-send re-check
db.sending.get_sent_emails(limit, profile_name=None)
db.sending.get_sent_statistics(profile_name=None)

# Followups (db.followups)
# scheduled_followups.last_error (TEXT): why a followup failed, e.g. reply mailbox not set
# up — written through db.followups.update_scheduled_followup by
# ScheduledFollowupController.mark_failed(reason), cleared by reschedule /
# mark_completed, shown in the tab
db.followups.cancel_pending_scheduled_followups() -> list[int]
                                  # one UPDATE ... WHERE status='pending' RETURNING id,
                                  # so a followup starting in the same instant stays 'running'
db.followups.get_companies_for_followup(days, profile_name=None)

# Release test sends (undo of test-mode runs; db.sending) — see TestReleaseController
db.sending.count_sends_to_recipient(email) -> {profile_key: rows}
                                  # read-only preview, all profiles
db.sending.delete_sends_to_recipient(email) -> {profile_key: rows}
                                  # deletes emails_sent_* rows addressed to one
                                  # recipient + their sent_log rows, in ONE
                                  # transaction (ensure_sent_log() only upserts
                                  # and can never prune, so a stale mirror row
                                  # would block the company forever).
                                  # Blank/'@'-less input raises ValueError;
                                  # contact forms untouched.

# Contact form tracking (db.forms)
db.forms.mark_form_result_atomic(company_id, status, ..., profile_name=None)
db.forms.get_sent_forms(profile_name=None)
db.forms.get_contact_forms_stats(profile_name=None)

# Profile isolation (db.profile_tables)
db.profile_tables.ensure_profile_tables(profile_id)
```

## Connection settings

`config.json` → `database.postgres_host`, `postgres_port`, `postgres_database`,
`postgres_user`, `postgres_password` (Settings tab or setup wizard). The old
`database.type` / `sqlite_path` keys are removed on load, with a warning when
they still selected SQLite.

## Campaign Filter Engine (columnar, 2026-07)

| File | Purpose |
|------|---------|
| `filter_engine.py` | `FilterEngine` + all filter/dedup rules. Public API: `load` (synchronous: `build_context(db, profile_id)` — any thread, engine unchanged — then `install(ctx)`, GUI thread; `install(None)` marks it not loaded), `recompute_all`, `count`, `marginal`, `raw_excluded`, `get_included`, `count_included` (how many of an ID set pass — used to take companies held by a running campaign off the count), `count_matching_plz`, `read_sent_history(db)` (any thread: reads the loaded profile's sent history aligned to the current snapshot, engine unchanged) and `apply_sent_history(history)` (GUI thread: drops only the 6 sent-dependent rule masks, company-data masks stay cached; a result for an older snapshot is refused), `invalidate` (full rule-cache reset, e.g. after reserved-IDs changes), `set_wz_store` (new WZ codes snapshot: aligned to the loaded rows, only the `wz_codes` mask dropped; `load()` re-aligns), `realign_wz_if_stale` (after a background `load()`: `FilterContext.wz_source` records which snapshot the rows were aligned from; when a newer one arrived during the load it is aligned now — `MainWindow._on_engine_loaded`), `wz_marginal` (excluded only by WZ, of which not analysed yet), `wz_not_analysed`, `has_wz`, `company_store`. Rule `wz_codes` (`WZCodeRule`): active when `EngineParams.filter_wz_codes` is non-empty or `wz_invalid` is set (the profile's assignment could not be read: every row is excluded); keeps rows whose primary code (`wz_match='primary'`) or any of whose four codes (`'any'`) lies in an assigned subtree; not analysed, refused and "WZ data not loaded yet" rows are excluded. |
| `columnar_store.py` | `CompanyColumnStore` — numpy-backed columnar snapshot of `companies` (~130 B/company incl. dedup indexes). `StoreBuilder` ingests streamed rows or legacy `CompanyRecord` dicts. |
| `app_data_cache.py` | `AppDataCache` — Session-lifetime cache for FilterEngine data slices: columnar company store (`get_company_store()` — primary engine path), legacy record dict (`get_companies()`), per-profile + cross-profile sent history. Explicit invalidation only (`invalidate_companies`, `invalidate_sent`, `clear_all`). It loads through `store_snapshot` and `columnar_store`, so it belongs to this layer |
| `dedup_settings.py` | `DeduplicationSettings` dataclass shared by UI and engine. |
| `shared/org_key.py` | Organisation-identity keys: `registered_domain`, `email_domain`, `name_core`, `word_prefix`. Pure functions, no Qt/DB imports; in `shared/` because the e-mail import and the reply scanner use them too. |

Design (chosen over SQL-side filtering to keep the live per-rule "−N excluded"
counters instant and all dedup semantics in one language):

- **Dictionary encoding** — categorical columns (country/plz/city/industry/
  source) are stored as int32 codes + unique-string
  lists. LIKE tags are matched against the *uniques* (~12k cities), never
  against millions of rows.
- **Dedup keys as int64 hashes** — website/email/phone/CEO/two address keys/
  three organisation keys; 0 = "no value". A kind may span several key columns
  (`_DEDUP_KEY_COLUMNS`); they are concatenated into one entry stream so a
  collision on any single key groups the rows. Grouping runs on cached sorted
  orders (`dedup_entries`),
  prebuilt off the UI thread during the background engine load
  (`warm_dedup_orders`). History-dedup ("already contacted") is a segmented
  max over the same groups — no per-call set building.
- **Rules return bool masks**; counts/marginals come from a per-row coverage
  counter (`coverage == 0` → included; `mask & coverage == 1` → marginal).
- **Loading**: `db.filter_data.load_filter_data_columnar()` streams rows
  through a server-side cursor straight into the builder (never materialises
  the full row list); `build_store_from_db()` calls it. `load_filter_data()`
  (record dicts) remains for `AppDataCache.get_companies`.
- **Scale**: measured on synthetic 5M rows — 647 MB store, cold full
  recompute 1.6 s (once per load, all rules), single-filter change 150 ms,
  count + 9 marginals 26 ms. Beyond ~10-30M rows the intended next step is
  swapping the store for an embedded OLAP backend (DuckDB) behind the same
  `FilterEngine` API.

### Organisation dedup (`same_organisation`, 2026-08)

German Verbände typically run a Zentrale plus one branch per Bundesland. The
branches share a name and differ only by a suffix ("… Landesverband Bayern"),
but each has its own hostname and its own mailbox — so `same_website` never
sees them as one organisation and every branch gets mailed separately.

`SameOrganisationDedup` groups on three keys at once (`shared/org_key.py`):
registrable domain (collapses `berlin.jugendverband.example` into `jugendverband.example`), non-freemail
mail domain, and the **name core** — the name truncated at the first branch
marker (`Landesverband`, `Kreisverband`, `Geschäftsstelle`, `Bistum`, …) with
the region token stripped.

Keying on the branch suffix rather than a leading word count is deliberate.
German association names have formulaic prefixes and carry identity in the
tail: grouping a 9,507-row Verband list by its first three words puts
**205 unrelated medical societies** in one group (`Deutsche Gesellschaft für
Musterkunde` + `… für Beispielkunde` + 203 more). Raising N trades false merges for
missed branches but never separates the two cases. The word-count rule is
still available to users, gated behind `ui/dialogs/org_group_preview_dialog.py`
so groups are confirmed before anything is dropped; confirmed IDs arrive as
`EngineParams.manual_excluded_ids`.

Freemail domains (`t-online.de`, `web.de`, …) and shared web hosts
(`wordpress.com`, `jimdofree.com`, …) are blocklisted to key `0`. Without that,
the 59 rows sharing `t-online.de` in that list would collapse into a single
"organisation".

The rule is engine-only, like every campaign filter: re-expressing a ~40-token German
vocabulary as SQL would create a second implementation that must stay in
sync, and drift would silently change who gets mailed.

Behavioural reference: `test/legacy_filter_engine.py` (frozen set-based
engine) + `test/test_filter_engine_parity.py` (randomized equivalence tests;
runs with `same_organisation=False` since the reference predates the rule —
its own coverage is `test/test_org_key.py` and `test/test_org_dedup_rule.py`).
Benchmark: `python test/benchmark_filter_engine.py [n_rows]`.

## Tables

| Table | Scope | Purpose |
|-------|-------|---------|
| `companies` | Shared | Company master data |
| `emails_sent_<profile>` | Per-profile | Email campaign tracking |
| `contact_forms_sent_<profile>` | Per-profile | Contact form submission tracking |
| `contact_forms` | Shared | Form analysis results (does the site have a usable form?) |
| `discovery_runs` | Shared | One AI market-research run: query, model, counters, tokens (PostgreSQL only) |
| `discovery_candidates` | Shared | Every candidate a run produced — accepted and rejected — plus the review flag (PostgreSQL only) |

## Base schema: `schema/baseline.sql`

A schema-only `pg_dump` of the production database (PostgreSQL 17, taken
2026-12-02), cleaned of the legacy tables the app no longer reads and of the
per-profile tables. The Alembic revision `0001_baseline`
(`../migrations/versions/`) applies it when the database has no `companies`
table and otherwise catches an older database up; the app runs it on start
through `migrate.connect_migrated()`, before the main connection opens. So a new
installation only needs an empty PostgreSQL database.
`test/test_base_schema.py` and `test/test_migrations.py` cover it. The file keeps the legacy columns
`is_excluded` / `exclude_reason` because it is a faithful copy; code never
uses them. For the same reason it keeps the original name of the `companies`
touch function; revision `0004` renames it to `companies_touch_updated_at`.
Frozen builds must bundle `database/schema/baseline.sql`.

## Discovery tables (PostgreSQL only)

Created by the Alembic baseline revision; the hand-applied history is
`../migrations/archive/011_discovery_pg.sql`.

**No column was added to `companies`.** One there would ripple into
`columnar_store.py`, `filter_engine.py` and the parity suite. Discovered
companies are tagged with `companies.source = 'discovery:<slug>'` (slug derived
from the *refined query*, so repeat searches of one product reuse a single
Source value); which run produced a row lives in `discovery_candidates`.

| Method | Description |
|--------|-------------|
| `db.discovery.create_discovery_run(...)` / `finish_discovery_run(run_id, status, stats)` | Run lifecycle + final counters (saved / existing / rejected, tokens, LLM calls) |
| `db.discovery.get_discovery_runs(limit)` | Newest-first run list for the UI selector |
| `db.companies.find_companies_by_domains(domains)` | `{domain: company_id}` for domains already in the DB. Expands each domain into its exact URL spellings and matches the indexed `website` / `final_url` columns — a discovery batch is small, so this beats a normalising regexp scan over the whole table |
| `db.discovery.insert_discovery_company(name, website, source_tag)` | Insert a discovered company (name + website + source only; enrichment fills the rest) |
| `db.discovery.save_discovery_candidate(run_id, candidate)` / `get_discovery_candidates(run_id)` | Per-run candidate rows; the getter LEFT JOINs `companies` so the review table always shows post-enrichment data |
| `db.discovery.set_discovery_candidates_approved(ids, approved)` | The review flag — `FALSE` excludes a company from the campaign hand-off without touching `companies` |
| `db.discovery.delete_discovery_company(candidate_id)` | Hard-delete a discovery-created company row. Refuses (`'kept'`) when the row's `source` no longer matches the run's tag, or when any per-profile sent table references it — a contacted company can never be deleted here |

`db.enrichment.get_companies_for_unified_enrichment` gained an optional `filter_ids` kwarg
(PostgreSQL only) so discovery can enrich exactly the batch it just imported
rather than everything sharing its source tag.

## `site_crawl_cache` (PostgreSQL only)

One compact document per crawled website, written by
[`enrichment/site_extractor`](../enrichment/site_extractor/README.md) so a
re-run reads the verdict instead of re-crawling. Created by the Alembic
baseline revision; `migrations/archive/012_site_crawl_cache_pg.sql` is the
hand-applied history.

| Column | Purpose |
|---|---|
| `website` | Primary key. Several companies share one site, so the cache is keyed by site rather than by company |
| `compact_doc` | JSON `CompactSiteDoc`, opaque to the database so its format can change without a migration |
| `content_hash` | sha256 of the assembled text — unchanged means nothing downstream needs recomputing |
| `signal_score`, `status` | `ok` / `empty` / `dead` / `junk`, with the score behind the verdict |
| `fetch_method` | `http`, `playwright`, or `http:<failure kind>` for a dead site |
| `fetched_at` | Drives the TTL |

Methods (`db.site_crawl`, `repositories/site_crawl.py`): `upsert_site_crawl`,
`get_site_crawl`, `iter_site_crawl`, and the two batch reads the WZ
classifier uses: `filter_uncrawled_websites(websites)` (the websites without
any row, in input order) and `get_site_crawls(websites)` (many rows at once,
documents included, for exports).
`upsert_site_crawl` runs under the database's write lock: without it, one
thread's failed write would roll back another thread's insert on the shared
connection (`test_wz_storage.py` reproduces that).

`iter_site_crawl(limit=None, statuses=None)` streams the whole cache through a
server-side cursor for offline analysis of the documents as a body — what
[`eval/`](../eval/README.md) samples from. Streamed rather than fetched whole
because the cache holds one row per website against a 1.2M-company corpus, and
it rolls back on the way out so a read-only guest never leaves the connection
idle-in-transaction while the app wants a schema lock.

Indexes are named `idx_site_crawl_*` rather than `idx_scc_*`: index names are
unique per schema and `scheduled_campaign_companies` already owns
`idx_scc_status`, so the shorter prefix would silently create nothing.

## Legacy: `industry_ai_category` / `industry_ai_subcategory`

Since 2026-10-12 campaigns select industries by **WZ 2025 codes** (profile
`wz` section → `wz_codes` rule, see below). The two AI-category columns are
**legacy, read-only data**: no new queries, filters or UI on them. The
campaign filter store no longer loads them (`SNAPSHOT_FORMAT_VERSION` 3), the
filter rule params `filter_industry_ai_category_tags` /
`filter_industry_ai_subcategory_tags` and the profile × AI-category matrix
(`profile_ai_matrix` in `config.json`, dropped on load as a stale key) are
gone, and `get_distinct_values` no longer serves them. What still touches
them: the enrichment that writes them (`workers/unified_enrichment_worker.py`,
`workers/batch_enrichment_worker.py`, `update_industry_by_website`), the CSV
export and the legacy `load_filter_data()` record path.

## WZ codes per company: `wz/code_store.py` (PostgreSQL only)

One snapshot of every analysed company's current WZ 2025 codes serves both the
WZ tab's tree counts and the campaign filter's `wz_codes` rule, so the number
at a tree node is the number the filter can select.

- `WzStore(db).load_wz_code_store()` streams one row per company whose
  website has a current verdict (`wz_site_current`), with `junk_website`, the
  website and the four codes by rank (all NULL = refused), through a named
  cursor in 50k chunks. Run it on a dedicated connection. `should_stop`
  is polled after every chunk (`WZLoadCancelled`, rolled back); a query
  running on the server is stopped with `conn.cancel()` from another thread. The website goes
  out as `hashtextextended(website, 0)` (PostgreSQL 11+), and the read sets
  `enable_mergejoin = off` and `work_mem = 128MB` for its own transaction:
  at full size (2.41M sites, 4M codes) 21 s on the server instead of 31 s,
  33 s until the store is built, `count_by_node` 3 s, cache file 62 MB.
- `WzStore(db).get_wz_fingerprint()`: count of `wz_site_current` + every
  run's id / published / updated_at / site counters + `db.filter_data.get_store_watermark()`.
  None when the WZ tables or the watermark are missing.
- `WZNodeIndex`: the 2,030 catalog nodes as int16 positions; `ancestors`
  table (one column per level, last row a "no code" sentinel);
  `covered_mask(codes)`.
- `WZCodeStore` (ids sorted, `junk`, `site_h`, `codes` n×4 int16, −1 = none;
  a row with no primary is a refusal). `aligned_to(company_store)` lines it up
  with the filter engine's store by id; missing rows = not analysed.
  `save_npz` / `load_npz`.
- `count_by_node(store, index, main_store)` → `WZCounts`: per node, companies
  whose **primary** code is in the subtree (additive), companies with **any**
  code in it (each company once), the same per website, totals coded /
  refused, and "not analysed yet" (non-junk companies with a website in the
  main store without a verdict). Junk companies never count.
- Disk cache `app_data/cache/wz_codes.npz` + `wz_codes.meta.json`, keyed on
  DB identity, catalog and fingerprint: `load_or_build_wz_store(db, dir,
  on_stale, should_stop)` returns the cache when fresh (`should_stop` ends
  it with `WZLoadCancelled` before and during the read); when stale it hands the old store
  to `on_stale` first (stale-while-revalidate), then reads afresh.

## WZ 2025 classification (PostgreSQL only)

Versioned WZ 2025 industry codes per website, for the classifier in
[`enrichment/wz_classifier`](../enrichment/wz_classifier/README.md). Created by
the Alembic baseline revision from the same statements as `WZ_DDL` (which the
export script writes for another database); `test/test_wz_storage.py` pins the
two together.

**Keyed by website, not by company.** A code is a function of (website
document, classifier configuration), and `site_crawl_cache` is keyed the same
way: by the `companies.website` value exactly as stored, without
normalisation. Companies resolve through `companies.website` at read time, so
a company inserted after a run still gets its site's codes. There is no foreign
key to `companies` and no column added to it.

| Table | Purpose |
|---|---|
| `wz_runs` | One row per classifier configuration. `config_key` is a sha256 over the classifier version, WZ version, judge model, thinking budget or level, temperature, max_output_tokens, top_k, execution mode (`interactive` / `batch`), variant tag, the sha256 of the prompt, of `catalog.json` and of the index file, and the embedding space key, computed by the batch layer: the same configuration resumes the same run. Each component is a column too (`thinking_level`, `max_output_tokens`, `execution_mode`, `variant` and `catalog_sha256` included), `contacts_sha256` (the Impressum block of a `--contacts` run, else NULL) and `candidate_config`: how the candidates were ranked and shown (JSON, NULL for the plain embedding ranking; added after migration 014 first shipped, so the baseline revision and `batch export` add it to an older table). Holds `published`, `status` (running / stopped / completed / quota_exhausted / failed), usage counters (`cached_tokens` included), `cost_usd`, and `notes`: one JSON line per invocation with the sample it worked on |
| `wz_site_results` | One verdict per (website, run): `coded`, `refused` or `error`, the `content_hash` of the document it was made for, `contacts_applied_at` (when the contacts were last written into `companies`), evidence, reasoning (NULL since the judge stopped writing it, 2026-10-11), tokens and `attempts`. `pending_hash` / `pending_attempts` / `pending_error` count failed tries on a newer document of a site whose verdict stays in place. `contacts` (JSONB, NULL unless the run used `--contacts`): the CEO, e-mail and address the judge read from the Impressum |
| `wz_site_codes` | Up to four codes per verdict (`WZ_MAX_CODES`): `rank` 1 is the primary activity, 2–4 secondary. Tables made before 2026-10-12 allowed ranks 1–3; the baseline revision widens the check (`NOT VALID`, no scan) |
| `wz_site_current` | Per website, the verdict in use: the coded or refused verdict of the newest (most recently created, highest id) published run that has one |
| `wz_retrieval_cache` | Top-K candidates per (website, embedding space, index file), so spaces and index builds never evict each other. An entry is valid while its `content_hash` matches the site's current document; a re-run with another judge does not embed again |
| `wz_batch_jobs` | One Gemini Batch API job of a run, written before anything is uploaded: unique `display_name` (sent to Google too, so a job whose creation was cut off can be found again), `job_name`, input and result file, `results_path` / `results_sha256` (the downloaded results, saved on the polling PC before they are parsed), `state` (local `preparing` / `uploaded` / `abandoned` / `submit_failed` / `quota_refused`, else the remote `JOB_STATE_*`), request and website counts, worst-case, estimated and actual cost, `estimated_tokens` (input it puts in the key's batch queue, held against Google's enqueued-token limit; added after the table first shipped, so the baseline revision adds it to an older copy), actual tokens, `error` (also why a job is held), `task` (`judge` for WZ verdicts, `contacts` for the Impressum contacts stage), `model` (a job runs one model; the queue limit counts it there) and `prompt_sha256` (a contacts job's prompt), all three NULL on older jobs, which read as judge jobs of the run's model, and `resolved_at` once every request has its outcome |
| `wz_batch_requests` | The key → website mapping of a job, one row per website: `request_key` (websites with identical documents share one JSONL line; one of them `is_primary` and carries its tokens), `content_hash`, `language`, `score_margin`, the `candidates` exactly as offered, and `outcome` / `resolved_at`, set in the same transaction that stores the verdict |

Rules the methods of `WzStore(db)` (`wz/`) enforce:

- An `error` never overwrites a coded or refused verdict of the same run.
  `attempts` counts tries on one document and restarts at 1 when
  `content_hash` changes.
- A site whose newer document keeps failing does not stay queued forever.
  Its errors are counted as pending tries next to the old verdict, which
  keeps its codes and pointer. After `max_attempts` tries on that document
  the queue skips the site and `count_wz_scope` counts it as `failed`. A
  verdict on the new document replaces the old one and clears the count.
- A newer published refusal replaces an older code; an error never becomes
  current. Publish, unpublish and delete recompute the affected pointers, and
  old runs' rows stay intact and comparable.
- "Newest" means the most recently created configuration, i.e. the highest
  run id. That is deterministic and independent of publish order: an older
  run republished never wins over a newer published one. A newer run's verdict
  on an older document of a site also beats an older run's verdict on the
  current document, until the newer run re-classifies the changed site (its
  queue picks the site up). That is acceptable: a newer configuration exists
  because it judges better, most content changes are cosmetic, the staleness
  heals itself, and picking a pointer per site by document freshness would let
  an outdated configuration, re-run for a comparison, take over sites at
  random.
- Every write that can move a pointer (store, publish, unpublish, delete,
  recompute) first takes one transaction-scoped advisory lock
  (`_WZ_POINTER_LOCK`), so two PCs never move pointers from stale snapshots.
- No WZ write waits forever. Every one runs under
  `lock_timeout = WZ_LOCK_TIMEOUT` (30 s) and raises the retryable
  `database.wz.WZBusyError` when that runs out, having written nothing.
  `idle_in_transaction_session_timeout = WZ_IDLE_TIMEOUT` (300 s) makes the
  server end the session of a PC that stalls while holding the locks.
  Without these two settings, a crashed or sleeping PC would hold the pointer
  lock until TCP keepalive gave up, about two hours on Windows.
- A `BaseException` such as KeyboardInterrupt rolls a WZ transaction back like
  any error; it is re-raised.
- Scopes are the named, parameter-free predicates of
  `database/wz/scope.py`; any other name raises `ValueError`, and
  there is deliberately no scope for all companies.

| Method | Description |
|---|---|
| `get_wz_scope_websites(scope)` | Distinct non-empty websites of a scope, sorted by the database collation |
| `count_wz_selection(selection, run_id=None)` | For a `WZSelection` (a scope narrowed by the AI Enricher filter; junk-flagged websites never count): `websites`, `crawled`, `crawled_ok`, `dead`, `unusable`, `classified`, `contacts` |
| `next_wz_uncrawled(selection, limit, seed)` | The selection's next websites without a crawl cache row, in the `md5(website \|\| '\|' \|\| seed)` order a `--sample` draws in |
| `wz_clock()` | The database's `clock_timestamp()`, the clock `fetched_at` is written by |
| `get_wz_dead_websites(selection, before, limit)` | The selection's `dead` crawls older than `before`, longest dead first: the pipeline's one retry per pass |
| `get_wz_selection_queue(selection, run_id, limit, max_attempts, skip_classified=False)` / `get_wz_selection_contacts_queue(...)` | The judge / contacts queue read from the selection instead of a website list (same conditions, shared SQL), without websites whose request of that task is open; earliest crawled / classified first. Neither contacts queue holds a website whose every company already has a CEO and an e-mail. `skip_classified` (the app's analysis): also without websites whose current verdict (`wz_site_current`) comes from another run and without websites with a judge request open in ANY run, so a new classifier never pays twice |
| `get_wz_current_contacts_queue(selection, limit, max_attempts=None)` | The contacts queue over each website's CURRENT verdict, whichever run gave it: `(run_id, website)` pairs, oldest verdict first; the app's pipeline submits each run's websites on that run |
| `count_wz_scope(scope, run_id=None)` | `websites`, `companies`, `crawled`, `crawled_ok`, `uncrawled`, `published`, `classified`, `failed`, `to_classify`, plus `<part>_websites` and `<part>_companies` per scope part, so a part that silently matches nothing shows up as a zero |
| `get_wz_docs_to_classify(websites, run_id, max_attempts=3)` | A run's queue: cache status `ok` and no result, a changed `content_hash` with tries left on it, or an error with tries left. `attempts` is the tries already spent on the returned document. Rows carry the full document, so pass a few hundred websites at a time |
| `get_wz_reusable_results(run_id, content_hashes)` | The same run's verdicts for identical documents, already in `store_wz_results` shape |
| `get_wz_retrieval(websites, space_key, index_sha256)` / `store_wz_retrieval(rows)` | The retrieval cache |
| `store_wz_results(run_id, results)` | One transaction: upsert the verdicts, replace the run's codes per site, move the pointers when the run is published and newest, and record errors on newer documents as pending tries. Returns how many results were recorded (an error on the document a verdict already covers is ignored and not counted) |
| `get_or_create_wz_run(config_key, fields)` | `(run_id, created)`. Resuming marks the run `running` again; a key whose stored settings differ raises |
| `add_wz_run_usage(run_id, delta)` / `finish_wz_run(run_id, status)` / `list_wz_runs()` | Counters, how a run ended, and the newest-first run list with `current_sites` |
| `set_wz_run_published(run_id, published)` / `delete_wz_run(run_id)` / `recompute_wz_current(websites=None)` | Pointer maintenance; the first and last return how many websites' current verdict changed, `delete_wz_run` how many results it deleted |
| `get_wz_measured_cost(judge_model, min_sites=200, execution_mode=None)` | USD per coded or refused site measured on earlier runs of the model (of one execution mode: the Batch API bills half), or None when fewer sites back it |
| `compare_wz_runs(run_a, run_b)` | `(website, primary_a, primary_b)` for the documents both runs judged; `""` is a refusal |
| `iter_wz_assignments(chunk_size=50_000)` | `(company_id, primary, secondary_1, secondary_2)` in chunks through a server-side cursor, rolled back on exit. Iterate on a dedicated connection: another thread's commit on the same one would close the cursor |
| `get_wz_codes_for_companies(company_ids)` / `get_wz_codes_for_website(website)` | Current codes for display; a refusal is an empty list |
| `wz_tables_exist(with_added_columns=False)` | Whether every WZ table exists, without creating any (reads `pg_class`, so tables another session created meanwhile are seen inside an open read transaction); with `with_added_columns`, also every column added after the tables first shipped (`_WZ_ADDED_COLUMNS`), which writers need |
| `get_wz_queue_websites(websites, run_id, max_attempts)` | Which of the websites `get_wz_docs_to_classify` would return, without the documents (same SQL, `_WZ_QUEUE_SQL`) |
| `get_wz_scope_website_parts(scope)` | `{website: (part, ...)}` for every website of a scope; the batch draws stratified samples from it. Touches only `companies` |
| `append_wz_run_notes(run_id, text)` | Appends one line to a run's notes; the batch logs each invocation's sample there |
| `get_wz_site_overview(websites)` | Per website: company names, crawl status, `fetched_at`, `content_hash`, `signal_score`. Touches only `companies` and `site_crawl_cache` |
| `get_wz_run_contacts(run_id, after=None, limit=None, pending_only=False)` | `(website, contacts)` of a run's coded and refused results whose contacts were read successfully from their current document, by website; `after`/`limit` page it for `apply_run_contacts`, `pending_only` leaves out those already written into `companies` |
| `mark_wz_contacts_applied(run_id, websites)` | Sets `contacts_applied_at`; a new read of the contacts clears it |
| `get_wz_contacts_queue(websites, run_id, max_attempts=None)` / `get_wz_contacts_queue_websites(...)` | What the contacts stage still has to read: coded and refused verdicts whose crawled document still matches, without a successful read of it, and fewer than `WZ_CONTACTS_MAX_ATTEMPTS` (3) failed reads; with `compact_doc`, whose `impressum` the prompt shows |
| `store_wz_contacts(run_id, results)` / `store_wz_contacts_batch_results(job_id, run_id, items)` | Write `wz_site_results.contacts` and nothing else, under the pointer lock. Only a verdict for the same document takes them; a failed read never replaces a successful one and counts its attempt. The batch variant claims a contacts job's requests once and adds the usage to the run's `contacts_*` counters and the job, never to the WZ counters |
| `get_wz_results(run_id=None, websites=None)` | Stored verdicts with their codes, the run's model, mode, published flag and whether the row is current, for reports, `show` and exports |
| `wz_recompute_sql(affected_table=None)` | The pointer recompute statement as text, so an exported script moves pointers exactly as the app does; `WZ_POINTER_LOCK` is its lock key |
| `create_wz_batch_job(run_id, display_name, requests, ..., estimated_tokens=None)` / `update_wz_batch_job(job_id, fields, stamp, only_unresolved=False)` | Record a batch job, its estimated tokens in the key's batch queue and its key → website rows before anything is sent, then its upload, remote name and state. With `only_unresolved` the write happens only while the job is open, checked in the same statement, and returns False otherwise: the submitter never revives a job another process released |
| `get_wz_batch_jobs(run_id=None, unresolved_only=False, task=None)` / `get_wz_batch_requests(job_id, unresolved_only=True)` / `get_wz_open_batch_websites(run_id, task="judge")` | Jobs with their open request count, `task`, `model` and their run's `judge_model` (the batch queue limit is per model), a job's requests, and the websites still in flight for one task (the batch keeps them out of a resubmission; an open contacts request never blocks classifying a site) |
| `count_wz_server_releases(run_id, websites, task="judge")` | How often each website's batch line failed with a 5xx and went back unattempted (releases of jobs that delivered results only); the batch layer turns the third into an error |
| `store_wz_batch_results(job_id, run_id, items)` | Claim open requests, store their verdicts (as `store_wz_results` would) and add their usage to the run and the job, in ONE transaction; returns the websites claimed. Polling twice, or after a crash half way, never stores or counts a line twice |
| `resolve_wz_batch_job(job_id)` | Marks a job resolved once none of its requests is open |
| `try_lock_wz_run(config_key)` / `unlock_wz_run(config_key)` / `wz_run_lock_holder(config_key)` | A session-level advisory lock per run configuration (`_WZ_RUN_LOCK` "WZRL" plus 32 bits of the key's sha256), taken without waiting: the batch holds it while it judges or submits, so two PCs never send the same documents. It goes with the connection, so a crashed process frees it. The holder lookup reads `pg_locks` / `pg_stat_activity` for the refusal message |

## Known debt

The queries in the repositories and `wz/` were extracted verbatim from one
large database class, so they keep its shape:

- **Long methods.** 59 functions in this package run past 50 lines; the
  longest are `WzStore._wz_store_rows` (139), `db.sending.mark_followup_sent`
  (134), `WzStore.count_wz_scope` (118), `db.sending.mark_email_sent` (105)
  and `WzStore.create_wz_batch_job` (104). Splitting them is planned work, each method with its tests first.
- **Broad excepts.** 132 `except Exception` / bare handlers in this package,
  many of them returning an empty result. One that also leaves the
  connection in an aborted transaction:
  `ProfileTables.get_all_profile_table_names` (`profile_tables.py`) swallows
  any error and returns `[]` without a rollback, so the next statement on
  that connection fails with "current transaction is aborted".
