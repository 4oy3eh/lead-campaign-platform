# migrations/

Schema changes of the PostgreSQL database.

| Path | What it is |
|------|------------|
| `env.py` | Alembic environment. Runs the revisions on the connection `database/migrate.py` hands in and refuses to run without one, so the `alembic` command line can never reach a database by itself |
| `script.py.mako` | Template for a new revision file |
| `versions/` | The revisions, applied in order by `database.migrate.upgrade()` (see `versions/README.md`) |
| `archive/` | Migrations that were applied by hand before Alembic; history only, nothing runs them (see `archive/README.md`) |

`alembic.ini` at the repository root holds only `script_location` and the
file name template, for writing revisions.

## Revisions

| Revision | What it does |
|----------|--------------|
| `0001_baseline` | Empty database (no `companies`): applies `database/schema/baseline.sql`. Any other database: the catch-up DDL that older app versions ran on every start (their `ensure_*` steps), copied verbatim; each statement runs only when the catalogue says its object is missing, so production (the source of the baseline) gets the stamp and no DDL. No manual `alembic stamp` is needed anywhere. `downgrade()` raises |
| `0002_wz_batch_jobs_key_fp` | Adds `wz_batch_jobs.key_fp` when it is missing (which Gemini key created a WZ batch job). `downgrade()` raises |
| `0003_ki_text_failures` | Creates `ki_text_failures` when it is missing (the days a firm got no AI letter text, per profile). `downgrade()` raises |
| `0004_touch_function_name` | Renames the `companies` touch function to `companies_touch_updated_at` when the old name is there and the new one is not; the trigger follows by OID. `baseline.sql` and 0001 keep the old name (frozen dump, merged revision). `downgrade()` raises |

## How upgrades run

The app opens its main connection only through
`database.migrate.connect_migrated()` (on start in `main._connect_database`,
and on the Settings tab's "Save and reconnect" in
`MainWindow.on_database_reconnect`): it checks the server, runs `upgrade()`,
then connects. The upgrade comes before the main connection, which idles
inside a transaction and would block DDL. The WZ command line tools do not
migrate; they refuse a database whose WZ tables are older than the code.

`database.migrate.upgrade(db_config, script_location)` opens its own
short-lived connection (`connect_timeout` `CONNECT_TIMEOUT`, 10 s, unless the
settings give one; `connect_migrated` uses it for the main connection too),
takes the transaction-scoped advisory lock
`MIGRATION_LOCK` (several PCs share one server: a second upgrade waits, then
finds nothing to do; it waits at most `MIGRATION_LOCK_WAIT`, 60 s, and then
raises `MigrationInProgressError`, which the app shows as "another PC is
updating the database, wait and try again", `startup.db_migrating`), and
runs every pending revision in **one transaction**:
a failing revision leaves the database exactly as it was. A revision that
runs out of its lock wait (typically an older app on another PC whose idle
connection still reads the table the catch-up must alter) raises
`connection.DatabaseBusyError`; nothing is changed, the stamp included, and
the app shows "the database is busy, close the app on the other PC and try
again" (`startup.db_busy`). A database stamped
with a revision this build does not know (a newer app version migrated it) is
left alone with a warning. SQLAlchemy is only Alembic's engine over psycopg2;
the app never uses it.

Tests call `upgrade()` directly (`test/test_migrations.py`, the conftest
fixture `pg_app_params`), always on a throwaway database from the conftest
fixtures. Tests that build a minimal schema take single statement groups of
`0001_baseline` through `test/revision_ddl.py`.

## Writing a revision

```bash
alembic revision --rev-id 0002 -m "short description"
```

- Hand-written SQL through `op.execute(...)`: no models, no autogenerate.
- Idempotent (`IF NOT EXISTS`, catalogue checks) and never dropping data.
  Old app versions on other PCs keep running against the same server.
- Bound waits on table locks (`SET LOCAL lock_timeout`), so a busy server
  fails the upgrade fast instead of hanging the app's start.
- A per-profile table change (`emails_sent_<uuid>`, `contact_forms_sent_<uuid>`)
  loops over the `pg_tables` rows matching
  `^(emails_sent|contact_forms_sent)_[0-9a-f_]+$` **and** updates
  `profile_table_ddl` in `database/profile_tables.py`, which
  `ensure_profile_tables` runs for new profiles at runtime.
- `downgrade()` raises: restore a backup instead.

## Frozen build

`migrations/` (with `env.py`, `script.py.mako` and `versions/*.py` as source
files) and `database/schema/baseline.sql` must be bundled as data. The app
resolves the directory through `shared.paths.get_resource_path("migrations")`.
