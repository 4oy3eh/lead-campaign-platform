# migrations/versions/

The Alembic revisions of the PostgreSQL schema, applied in order by
`database.migrate.upgrade()` (the app runs it through `connect_migrated()`
on start and on the Settings reconnect). How upgrades run and how to write a
revision: `../README.md`.

| File | Revision | What it does |
|------|----------|--------------|
| `0001_baseline.py` | `0001` | Empty database (no `companies`): applies `database/schema/baseline.sql`. Any other database: the catch-up DDL that older app versions ran on every start (`INDEX_DDL`, `FIRST_SENT_AT_DDL`, `SCHEDULED_DDL`, `DISCOVERY_DDL`, `SITE_CRAWL_DDL`, `WZ_DDL`, `WZ_ADDED_COLUMN_DDL`, `WZ_RANK_CHECK_DDL`, `SENT_LOG_DDL`, `WATERMARK_DDL`, `WATERMARK_TRIGGER_DDL`, in `STEPS` order), each statement run only when the catalogue says its object is missing (`STATEMENT_GUARDS`, `_needed`), under `lock_timeout` `LOCK_TIMEOUT`. `downgrade()` raises |
| `0002_wz_batch_jobs_key_fp.py` | `0002` | Adds `wz_batch_jobs.key_fp` (TEXT, nullable): the fingerprint of the Gemini key that created a WZ batch job (`shared.llm.failover.key_fingerprint`, never the key), so the poll asks with that key's project. Only when the catalogue says the column is missing, under `lock_timeout` `LOCK_TIMEOUT`; statements in `WZ_KEY_FP_DDL`. `downgrade()` raises |
| `0003_ki_text_failures.py` | `0003` | Creates `ki_text_failures(profile_id, company_id → companies ON DELETE CASCADE, day, reason)`, primary key `(profile_id, company_id, day)`: the days a firm got no AI letter text, per profile; the third distinct day files the firm failed (`db.sending.record_ki_text_failure`). Global like `scheduled_campaigns`, so `database/profile_tables.py` is not involved. Only when the catalogue says the table is missing, under `lock_timeout` `LOCK_TIMEOUT`; statements in `KI_TEXT_FAILURES_DDL`. `downgrade()` raises |
| `0004_touch_function_name.py` | `0004` | Renames the function behind `trg_companies_touch_updated_at` (`OLD_NAME`, the name in `baseline.sql` and 0001) to `companies_touch_updated_at` (`NEW_NAME`) with `ALTER FUNCTION … RENAME TO`; the trigger references the function by OID and needs no change. Only when the catalogue says the old function exists and the new one does not (`RENAME_NEEDED`), under `lock_timeout` `LOCK_TIMEOUT`; statement in `TOUCH_FUNCTION_RENAME_DDL`. `downgrade()` raises |

Rules for every file here:

- Hand-written SQL, idempotent, never dropping data; `downgrade()` raises.
- Never edit a revision once it is merged: write the next one.
- Tests take single statement groups of a revision through
  `test/revision_ddl.py` instead of copying the SQL.
