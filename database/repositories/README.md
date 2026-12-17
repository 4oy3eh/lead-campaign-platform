# database/repositories/ — core repositories

One class per domain, each `XRepository(db: Database)`. They are reached as
`functools.cached_property` attributes of `database.connection.Database`
(`db.sent_log`, ...), so every connection (one per thread) has its own set.

Rules:

- **Never cache the connection.** Always `self._db.connection` (the typed
  accessor: it raises `NotConnectedError` when there is none; check
  `self._db.conn is None` first where no connection is a normal case):
  `record_delivery`
  (workers/worker_base.py) reconnects in place, and the old connection object
  is then closed.
- **Cross-repository calls only through `self._db.<repo>`**, and acyclic:
  sending / forms / scheduled → `sent_log` → `profile_tables`;
  sending / follow-ups → `profile_tables`. Shared SQL fragments come from
  `../sql_filters.py`.
- **Imports:** stdlib, psycopg2, `database.*`, `shared.*`. Never `workers`,
  `ui`, `controllers` or `enrichment`. `Database` is imported for type hints
  only (`TYPE_CHECKING`), so `connection.py` can import the repositories.
- State is limited to caches that belong to the domain (`SentLogRepository`'s
  availability flag).
- Many method bodies were extracted verbatim from one large database class;
  their long bodies and broad `except Exception` blocks are known debt (see
  `../README.md`). New code follows the project rules.
- Each repository has real-PostgreSQL tests on a plain `Database` (conftest
  fixture `pg_core_db`): `test/test_repository_<domain>.py`.

Per-profile table names and DDL are not a repository: they live in
`../profile_tables.py` (`db.profile_tables`).

## `sent_log.py` — `SentLogRepository` (`db.sent_log`)

The `sent_log` table mirrors every insert, update and delete of the
per-profile sent tables, so sent-history reads are one indexed `GROUP BY`.
The per-profile tables stay the source of truth.

| Member | Description |
|--------|-------------|
| `BASE_KEY` | `'__base__'`: `profile_key` of rows from the base `emails_sent` / `contact_forms_sent` tables |
| `profile_key(profile)` | Class method: the `profile_key` of a profile UUID (the table suffix), `BASE_KEY` for none |
| `ensure_sent_log()` | The startup heal: idempotent backfill from every sent table; run by `database.migrate.connect_migrated()` on the app's main connection only. Failure is logged and marks sent_log unavailable |
| `available()` | Lazy probe whether `sent_log` exists, cached per repository (= per connection) |
| `mirror_upsert(cursor, profile, channel, src_id, company_id, status)` | Savepoint-guarded upsert on the caller's cursor, inside the caller's transaction; never raises |
| `mirror_delete(cursor, profile, channel, src_ids, company_ids)` | Savepoint-guarded delete, narrowed by each argument given; never raises |
| `mirror_status(cursor, profile, channel, status, src_id, company_id, old_statuses)` | Savepoint-guarded status update; never raises |

**Rule:** every method that INSERTs/UPDATEs/DELETEs rows in `emails_sent_*` /
`contact_forms_sent_*` mirrors the change through these helpers (enforced by
`test/test_sent_log.py`).

## `sending.py` — `SendingRepository` (`db.sending`)

Sent-email records in the per-profile `emails_sent_<suffix>` tables (the
`profile_name` argument is the profile UUID; None means the legacy base
table). Every write mirrors itself into `sent_log` on its own cursor.

| Method | Description |
|--------|-------------|
| `mark_email_sent(company_id, recipient_email, recipient_name, status, ..., pdf_count, profile_name, provider_message_id)` | Insert the first email (replacing the company's previous `failed` row); returns the row id; raises on failure |
| `mark_followup_sent(company_id, ..., profile_name, email_sent_id, error_message)` | Move the answered `sent_1` row to `sent_2` and store the followup's Message-ID, and the note when it may not have arrived; a row that moved on keeps its status; never duplicates a record |
| `record_ki_text_failure(profile_id, company_id, day, reason)` | Record a day on which the firm got no AI letter text in the global `ki_text_failures` table (revision 0003; the same day twice counts once); returns on how many distinct days it has failed for this profile within the last `KI_TEXT_WINDOW_DAYS` (30) days up to `day` (older rows stay and are ignored). The email worker files the firm failed on the third. Raises on failure |
| `clear_ki_text_failures(profile_id, company_id)` | Delete the firm's failed AI-text days for this profile; the email worker calls it after a sent mail and after filing the firm failed on its third day. Raises on failure |
| `update_email_status(email_sent_id, status, error_message, profile_name)` | Set status and error of one row |
| `get_email_status(email_sent_id, profile_name)` | Current status of one row, or None; `'superseded'` for a `sent_1` row whose firm got a later mail or its followup |
| `count_failed_companies(company_ids, profile_name)` | How many of the companies have a `failed` row |
| `get_sent_statistics(profile_name)` | Today's total / success / failed / last send |
| `get_sent_emails(limit, profile_name)` | Rows for the Tracking tab, newest first |
| `get_pending_emails(profile_name)` | Rows waiting for a reply (`sent_1` / `sent_2` with a Message-ID), for the reply check |
| `get_pending_emails_all_profiles(profile_names)` | The same for many profiles in one `UNION ALL` per 60 tables, each row tagged with `profile_name`; never swallows an error (see `../README.md`) |
| `count_sends_to_recipient(email)` / `delete_sends_to_recipient(email)` | Count / delete every record addressed to one recipient across all profiles; the delete removes the `sent_log` rows in the same transaction; a blank address raises `ValueError` |

## `forms.py` — `FormsRepository` (`db.forms`)

Contact forms: what the preparer found on a website (`contact_forms`, one row
per company) and the sends (per-profile `contact_forms_sent_<suffix>`,
mirrored into `sent_log`).

| Method | Description |
|--------|-------------|
| `upsert_contact_form(company_id, data)` | Insert or update one company's analysis result |
| `upsert_contact_form_for_website(website, data)` | The same for every company with that website in one `INSERT ... SELECT`; clamps `form_method` / `status` to their column widths; returns the row count |
| `mark_form_result_atomic(company_id, status, error_message, skip_reason, profile_name)` | Record a `sent` / `failed` submission (skip statuses are only logged); raises on failure |
| `get_contact_forms_stats(profile_name)` | Counts for the Contact Forms tab (analysis statuses plus this profile's sent forms) |
| `get_sent_forms(profile_name)` | Sent forms for the Tracking tab, newest first |
| `get_companies_for_forms_preparer(limit, overwrite, filter_countries, filter_industries)` | One row per website not analysed yet (`overwrite` re-queues all) |
| `get_companies_for_forms_sender(limit, profile_name)` | Companies with a `ready` form not yet sent by this profile; `form_fields` parsed. Here and in the next two each row carries `companies.final_url`, so the form engine counts the site the homepage redirects to as the firm's own. Here and in the next two, a form that may have arrived counts as sent, and a firm that is blocked, has replied, whose mail bounced or none of whose mails was sent is not offered |
| `get_companies_for_forms_start(params, limit)` | Start mode: companies not yet contacted by this profile, `ready` forms first, with the geo / CEO filters of `CampaignFilterParams` |
| `get_companies_for_forms_fast(profile_name, limit, test_address)` | Fast mode: companies this profile emailed that have a `ready` form, each once, with the KI text and letter dates of the newest email that was sent. An email to `test_address` (the one set in the app) or to an address saved with a test campaign does not count, unless it is the firm's own |

## `scheduled.py` — `ScheduledRepository` (`db.scheduled`)

Scheduled campaigns (`scheduled_campaigns`) and the companies reserved under
them (`scheduled_campaign_companies`). The campaign's `profile_id` decides
which per-profile tables the undo and block operations touch.

| Method | Description |
|--------|-------------|
| `create_scheduled_campaign(profile_id, profile_name, name, scheduled_date, time_start, time_end, ...)` | Insert a campaign; returns its id |
| `get_scheduled_campaigns(status_filter)` / `get_scheduled_campaign(campaign_id)` | All campaigns by date (optionally by status) / one or None |
| `update_scheduled_campaign(campaign_id, **kwargs)` | Update the allowed columns; other keys are ignored |
| `delete_scheduled_campaign(campaign_id)` | Delete it (its reserved companies cascade) |
| `add_companies_to_scheduled_campaign(campaign_id, company_ids)` / `replace_reserved_companies(campaign_id, company_ids)` | Reserve companies / replace the still-reserved ones; both refresh the counts |
| `get_scheduled_campaign_companies(campaign_id, status)` / `get_scheduled_campaign_companies_detail(campaign_id)` | Reserved companies joined with company data |
| `update_scheduled_company_status(campaign_id, company_id, status, error_message, sent_at)` | Per-company result; refreshes sent/failed counts |
| `get_reserved_company_ids()` | Companies reserved by any campaign (the load filter skips them) |
| `get_reserved_already_mailed(campaign_id)` | Reserved firms the campaign's profile mailed since the first campaign of its Reschedule chain was planned: a run whose status write failed left them reserved. A mail that may have arrived counts, a refused one and one to a test address of a test campaign do not |
| `release_scheduled_company(campaign_id, company_id)` | Unfreeze one company |
| `release_test_campaign(campaign_id)` | Undo a test campaign: delete its companies' rows from the profile's sent tables (and `sent_log`), release all; returns the emails deleted |
| `block_scheduled_company(campaign_id, company_id)` | Mark `blocked_by_user` and harden the profile's `emails_sent` row to `blocked` (inserting one for a never-mailed company) |

## `followups.py` — `FollowupsRepository` (`db.followups`)

Which first emails are due a follow-up (per-profile `emails_sent_<suffix>`
rows still at `sent_1`, joined with the company; both readers create a
missing profile table first) and the planned follow-up runs
(`scheduled_followups`).

| Method | Description |
|--------|-------------|
| `get_companies_for_followup(days_since_sent, profile_name)` | `sent_1` rows that are the last mail their firm got, with a Message-ID, older than the given days, with normalised CEO fields (`vorname`, `nachname`, `anrede`, ...) and the firm's `website` |
| `get_companies_for_followup_by_ids(email_sent_ids, profile_name)` | The same for chosen `emails_sent` ids (manual scheduled follow-ups) |
| `create_scheduled_followup(campaign_id, profile_id, profile_name, scheduled_date, email_sent_ids, time_start, delay_seconds)` | Insert a run; returns its id |
| `get_scheduled_followups(status_filter)` / `get_scheduled_followup(followup_id)` | All runs by date (optionally by status) / one or None |
| `update_scheduled_followup(followup_id, **kwargs)` | Update the allowed columns; other keys are ignored |
| `delete_scheduled_followup(followup_id)` | Delete one run |
| `cancel_pending_scheduled_followups()` | Cancel every pending run in one conditional UPDATE; returns the ids |
| `get_pending_followups_due()` | Pending runs whose date and start time have passed, on this PC's local clock |

## `companies.py` — `CompaniesRepository` (`db.companies`)

The `companies` table outside the enrichment pipelines (those are
`db.enrichment`): filter-widget helpers, the OSM import, the e-mail lead
import with its re-labelling and undo, and the rows a campaign sends to.

| Member | Description |
|--------|-------------|
| `IMPORT_COLUMNS` | The columns the e-mail lead import may write; anything else in its dict is dropped |
| `get_distinct_values(column, pattern, limit)` | Autocomplete: distinct non-empty `city` / `industry` / `country` / `source` values matching a LIKE pattern; another column raises `ValueError` |
| `count_companies_with_filters(filter_countries, filter_plz_list, filter_city_tags, filter_industry_tags, filter_source_tags)` | How many companies the geo / industry / source filters match (no sent exclusion) |
| `upsert_company_from_osm(company, skip_existing)` | Insert one OSM company; an existing `osm_id` or name + PLZ is skipped (the latter gets the `osm_id`); returns `'saved'` / `'skipped'` / `'error'` |
| `get_companies_without_osm_id()` / `set_company_osm_id(company_id, osm_id)` / `update_company_from_osm_match(company_id, data)` | The OSM ID backfill: candidates, the ID, the gaps the match fills (a junk website is replaced) |
| `get_companies_without_website(limit)` / `update_company_website(company_id, website)` | The Website Finder's input and write |
| `find_existing_companies(hosts, emails)` | E-mail lead import: companies already holding a bare host or an address, before anything is scraped |
| `insert_email_lead(fields)` | Insert one finished lead (keys limited to `IMPORT_COLUMNS`, name and source required, `unified_checked_at` stamped); 0 on failure |
| `get_company_sources(ids)` / `replace_company_sources(changes)` | Current sources / set them only where each still has the expected old value; returns the ids changed |
| `delete_imported_companies(ids)` | Undo of an import; a company a send already references stays; returns `(deleted, kept)` |
| `update_company_name_from_impressum(company_id, new_name, website_variants)` | Rename an OSM company that alone owns its website (the gate is in the WHERE clause); returns `(outcome, previous_name)` |
| `get_companies_by_ids(ids, limit)` | Full rows of the companies a campaign sends to, with the CEO name split into first / last |
| `find_companies_by_domains(domains)` | `{domain: company_id}` for domains already in the database, matched on their exact URL spellings against `website` / `final_url` |

## `enrichment.py` — `EnrichmentRepository` (`db.enrichment`)

What the validators and enrichers work on and what they write back to
`companies`. The website finders return one row per unique website (the
lowest company id), and the `*_by_website` writes reach every company on that
site.

| Method | Description |
|--------|-------------|
| `get_companies_for_validation(limit)` | Companies without a country, for `enrichment/run_validators.py` (0 = all) |
| `set_company_junk_website(company_id)` / `set_company_country(company_id, country)` | The validators' per-company writes |
| `get_companies_for_enrichment_validation(filter_countries, overwrite)` | One row per website for the validator pipeline; junk sites only with `overwrite` |
| `get_companies_for_ceo_validation(limit, country, plz_prefix, city, filter_plz_list)` / `get_companies_for_ceo_extraction(...)` | Companies with a CEO name to check / without one but with an Impressum URL |
| `update_company_ceo(company_id, ceo_name, ceo_gender)` | Write one company's CEO |
| `get_companies_for_industry_enrichment(...)` / `get_companies_for_ceo_finding(...)` / `get_companies_for_email_finding(...)` | One row per website still missing the AI category / CEO / e-mail (all with `overwrite`), filtered by geo, industry, source and PLZ |
| `update_ceo_by_website(website, ceo_name, ceo_gender)` / `update_email_by_website(website, email)` / `update_industry_by_website(website, category, subcategory)` | Write the result to every company on the site; return the row count |
| `set_junk_website_by_website(website)` / `reset_junk_website_by_website(website)` | Set / clear `junk_website` for the site |
| `get_companies_for_unified_enrichment(limit, filter_countries, filter_industry_tags, filter_source_tags, filter_plz_list, filter_ids, overwrite, recheck_days)` | One row per website missing industry, CEO or e-mail; skips junk sites, sites another company already redirects to, and (`recheck_days`) sites checked recently |
| `mark_unified_checked(website)` / `save_company_final_url(website, final_url)` | Stamp `unified_checked_at` / store the post-redirect URL |
| `update_company_unified_enrichment(website, data, overwrite_contacts)` | The unified write (`sql_filters.unified_enrichment_update`): AI fields overwrite, contacts fill gaps (an OSM row's e-mail is replaced), address fields fill gaps |
| `update_companies_unified_enrichment(items)` | The same for many `(website, data)` pairs in one transaction |

## `filter_data.py` — `FilterDataRepository` (`db.filter_data`)

The bulk reads behind the in-memory campaign filter engine
(`../filter_engine.py`, `../columnar_store.py`, `../store_snapshot.py`,
`../app_data_cache.py`).

| Method | Description |
|--------|-------------|
| `load_filter_data_columnar()` | Stream every company through a server-side cursor into a `CompanyColumnStore` (empty store on error); the engine's load path |
| `load_filter_data()` | The same as a `{id: CompanyRecord}` dict (the record path of `AppDataCache.get_companies`) |
| `load_sent_history(profile_id)` | `{company_id: latest sent_at}` of one profile: one `GROUP BY` over `sent_log`, or the per-profile UNION when `sent_log` is unavailable |
| `load_sent_history_all_profiles()` | The same across every profile (base-table rows left out, as the UNION does) |
| `get_store_watermark()` | Fingerprint of everything the store reads (companies count / max id / max `updated_at`, the ready contact forms); None when unavailable, so the snapshot is skipped |

## `discovery.py` — `DiscoveryRepository` (`db.discovery`)

AI market research: a run (`discovery_runs`) and every candidate it returned
(`discovery_candidates`). The duplicate check of a batch against existing
companies is `db.companies.find_companies_by_domains`.

| Method | Description |
|--------|-------------|
| `create_discovery_run(query, source_tag, requested_count, model, profile_id, refined_query)` / `finish_discovery_run(run_id, status, stats)` | Start a run (`running`) / stamp its end and final counters |
| `get_discovery_runs(limit)` | Newest runs first, for the run selector |
| `insert_discovery_company(name, website, source_tag)` | Insert a discovered company (name, website, source only); 0 on failure |
| `save_discovery_candidate(run_id, candidate)` / `get_discovery_candidates(run_id)` | Store one candidate (a domain once per run; 0 for a duplicate) / a run's candidates joined with the current company data and contact-form status |
| `set_discovery_candidates_approved(candidate_ids, approved)` | The review flag |
| `delete_discovery_company(candidate_id)` | Delete the company a candidate created; `'kept'` when its source is no longer the run's tag or any sent table references it |

## `site_crawl.py` — `SiteCrawlRepository` (`db.site_crawl`)

`site_crawl_cache`: one compact document per crawled website, written by
`enrichment/site_extractor` and streamed by the eval harness; the WZ classifier
reads it in batches (`filter_uncrawled_websites`, `get_site_crawls`).

| Method | Description |
|--------|-------------|
| `upsert_site_crawl(row)` | Store or refresh one site (`website` required; the document is an opaque string); runs under `db.write_lock`; a failure rolls back and raises |
| `get_site_crawl(website)` | One cached crawl with `fetched_at`, or None |
| `iter_site_crawl(limit, statuses)` | Stream the cache in website order through a server-side cursor; ends its read transaction afterwards |
| `filter_uncrawled_websites(websites)` | The websites without any cache row, in input order; reads in chunks of 10 000 through `db.read` |
| `get_site_crawls(websites)` | Many cached crawls at once, documents included, for the WZ export; chunks of 500 through `db.read` |

## `stats.py` — `StatsRepository` (`db.stats`)

The numbers of the Dashboard tab and the Profile Manager overview, and the
daily counters in `app_stats`. The cross-profile aggregates read `sent_log`;
the per-profile dashboard and the fallback without `sent_log` read the
per-profile sent tables (`profile_id` is the profile UUID, None the legacy
base table). The dashboard queries raise on a database error, after the
rollback in `Database.read`; `StatsController` logs and shows 0.

| Method | Description |
|--------|-------------|
| `increment_stat_today(key, amount)` / `get_stat_today(key)` | Daily counter in `app_stats` (e.g. `gemini_wait_seconds`) |
| `get_sent_counts_by_profile()` / `get_reply_counts_by_profile()` | `{profile_key: sent}` / `{profile_key: (waiting, answered)}` from one `sent_log` scan; empty without `sent_log` |
| `get_scheduled_counts_by_profile()` | `{profile_id: companies still reserved}` of pending / running scheduled campaigns |
| `get_cross_profile_dashboard_stats()` | `sent_today`, `total_sent`, `forms_sent`, `success_rate` across profiles from one `sent_log` scan; None without `sent_log` |
| `count_emails_sent_today(profile_id)` / `get_email_outcomes_today(profile_id)` | Today's email records / `{"success", "total"}` of one profile |
| `count_active_conversations(profile_id)` | Companies with an answered (`in_process`) email |
| `count_emails_sent(profile_id)` / `count_forms_sent(profile_id)` | Delivered emails / sent forms of all time |
| `get_daily_email_counts(profile_id, days)` / `get_email_outcomes(profile_id, days)` | Email records per day / `{"success", "failed"}` over the last `days` days |
| `get_failed_emails_today(profile_id)` / `get_failed_forms_today(profile_id)` | Today's failures with company name, city (and website) and error |
| `count_emails_sent_today_all_profiles()` / `count_emails_sent_all_profiles()` / `count_forms_sent_all_profiles()` / `get_email_outcomes_today_all_profiles()` | The cross-profile numbers as `UNION ALL` over every profile table, for a database without `sent_log` |
