# migrations/archive/

Schema and data migrations that were applied by hand, once, to the production
database. They are kept as history; nothing runs them and a new installation
never needs them:

- `database/schema/baseline.sql` — a schema-only dump of production taken
  after all of them — is applied to an empty database by the Alembic revision
  `../versions/0001_baseline.py`;
- the same revision catches an older database up (the DDL older app versions
  ran on start), and `ensure_profile_tables()` creates or extends the per-profile
  tables at runtime.

Schema changes go through Alembic revisions in `../versions/` (see
`../README.md`).

## Order of application

The numbers are not the order: 002–004 were SQLite files (deleted with the
SQLite backend), two files share 011, and 014 was written before 013. The order
below is the date each file entered the history of the original repository
(014 on the WZ branch), the closest record there is of the order they were
applied in. "Production" says whether the production schema of 2026-12-02
holds the result.

| # | File | Added | What it does | Production |
|---|------|-------|--------------|------------|
| 1 | `001_contact_forms_pg.sql` | 2026-03-17 | `contact_forms` table (one form analysis per company) | yes |
| 2 | `005_company_country_pg.sql` | 2026-03-17 | `companies.country` + index | yes, as `varchar(100)` (the file says `varchar(2)`) |
| 3 | `006_unified_enrichment_pg.sql` | 2026-05-07 | `companies.contact_form_page_url` | no: the column is absent and no code reads it |
| 4 | `007_company_final_url_pg.sql` | 2026-05-07 | `companies.final_url` | yes |
| 5 | `008_followup_message_id_pg.sql` | 2026-05-07 | `emails_sent.followup_message_id` | in the per-profile tables (via `ensure_profile_tables`), not in the legacy base `emails_sent` |
| 6 | `009_unified_checked_at_pg.sql` | 2026-06-14 | `companies.unified_checked_at` (also `0001_baseline`) | yes |
| 7 | `010_normalize_industry_ai.py` | 2026-06-14 | data only: maps free-form `industry_ai_category` labels to the taxonomy, blanks the rest | — |
| 8 | `011_emails_sent_pdf_count_pg.sql` | 2026-07-30 | `pdf_count` on `emails_sent` and every `emails_sent_<profile>` | in the per-profile tables, not in the base table |
| 9 | `011_discovery_pg.sql` | 2026-08-13 | `discovery_runs`, `discovery_candidates` (also `0001_baseline`) | yes |
| 10 | `012_site_crawl_cache_pg.sql` | 2026-08-19 | `site_crawl_cache` (also `0001_baseline`) | yes |
| 11 | `014_wz_classification_pg.sql` | 2026-10-03 | the WZ 2025 tables (also `0001_baseline`, whose WZ statements `test/test_wz_storage.py` pins to `WzStore.WZ_DDL`) | yes |
| 12 | `013_provider_message_id_pg.sql` | 2026-10-05 | `emails_sent.provider_message_id` | in the per-profile tables, not in the base table |

The usage lines inside the files point at this folder. `010` still runs
against the configured database (`python migrations/archive/010_normalize_industry_ai.py`,
dry run unless `--apply`).
