---
name: database
description: Use when working with database code in this project. Covers the PostgreSQL backend, query conventions, connection management, and migration rules.
---

# Database Patterns for Lead Campaign Platform

## Architecture Rule

PostgreSQL is the only backend (psycopg2). `database.connection.Database` owns
the connection, its `write_lock`, `transaction()` and `read()`, and exposes the
core repositories (`database/repositories/`) as attributes: `db.companies`,
`db.sending`, `db.sent_log`, `db.forms`, `db.scheduled`, `db.followups`,
`db.enrichment`, `db.filter_data`, `db.discovery`, `db.site_crawl`, `db.stats`,
`db.profile_tables`. WZ storage is separate: callers build `WzStore(db)` from
`database/wz/`; the core `Database` has no WZ attribute.

SQL lives only in `database/`. Controllers and workers call repository methods;
they never build SQL. A worker thread opens its own connection through
`WorkerBase.open_own_db(shared_db)` (raises `OwnConnectionError` instead of
falling back to the GUI thread's connection). A new query is a method on the
repository of its domain, a new domain a new repository.

The app's main connection opens through `database.migrate.connect_migrated()`
(probe, Alembic upgrade, connect, the `sent_log` startup heal).

## Query Rules

```python
# ✅ ALWAYS use parameterized queries (%s placeholders)
rows = self._db.read(
    "SELECT id, name FROM companies WHERE city = %s AND junk_website = FALSE",
    (city,),
    dict_rows=True,
)

# ❌ NEVER string interpolation — SQL injection risk
cur.execute(f"SELECT * FROM companies WHERE city = '{city}'")
```

Dynamic identifiers (per-profile tables such as `emails_sent_<uuid>`) come from
`database/profile_tables.py` (`table_name`, `suffix`), never raw f-strings with
user input.

Never reference `is_excluded` / `exclude_reason`; the junk flag is `junk_website`.

## Transaction Pattern

```python
def mark_checked(self, website: str) -> int:
    """Stamp unified_checked_at for every company on the website.

    Returns:
        How many rows changed.

    Raises:
        DatabaseBusyError: A lock wait ran past the timeout; nothing written.
    """
    with self._db.transaction(lock_timeout="30s") as cur:
        cur.execute(
            "UPDATE companies SET unified_checked_at = NOW() WHERE website = %s",
            (website,),
        )
        return cur.rowcount
```

- `db.transaction(lock_timeout, idle_timeout, advisory_lock)` takes the write
  lock, commits when the block ends and rolls back on anything else (also
  `BaseException`). Related writes share one block.
- `db.read(sql, params, dict_rows)` runs one read under the write lock, so it
  never interleaves with another thread's write; it rolls back and re-raises
  on error and otherwise leaves its transaction open (no commit).
- Repositories never cache `db.conn`: a reconnect replaces it in place.
- Do not swallow DB errors: let them propagate, or log with `logger.exception`
  and re-raise.

## Schema and Migrations

- The schema is Alembic's: `migrations/versions/`, applied by
  `database.migrate.upgrade()`, which the app runs through
  `connect_migrated()` (start and Settings reconnect) before its main
  connection opens (advisory lock, one transaction, unknown newer revision →
  warning). No manual `alembic stamp`, ever.
- `0001_baseline` gives an empty database `database/schema/baseline.sql` (a
  cleaned schema-only dump of production) and catches an older one up. Never
  edit the baseline or an applied revision by hand.
- A schema change is a new hand-written revision
  (`alembic revision --rev-id 0002 -m "..."`): plain SQL, idempotent
  (`IF NOT EXISTS`, catalogue checks), `SET LOCAL lock_timeout`, never dropping
  data; `downgrade()` raises. Per-profile tables: loop over the matching
  `pg_tables` rows and update `database/profile_tables.py` too.
- No DDL at runtime except `ensure_profile_tables` (new profiles).
- `migrations/archive/` holds the hand-applied migrations as history only;
  its README records their real order.
- Never drop columns in production — mark as deprecated first.

## Testing

- Test database code against a real PostgreSQL instance, not mocks of SQL:
  `mise run db-up` starts the compose server (127.0.0.1:55432).
- Use the `test/conftest.py` fixtures: `pg_server`, `pg_database` /
  `pg_module_database` (empty throwaway databases), `pg_app_params` (the app's
  schema, built by `database.migrate.upgrade()`), `pg_app_db` / `pg_core_db`
  (a connected `Database` on it, emptied first). They read only
  `LCP_TEST_PG_*`, never `config.json`.
- Stand-ins for `Database` use `MagicMock(spec=Database)`.
- `LCP_TEST_STRICT=1` (CI) turns every skip, e.g. "PostgreSQL not reachable",
  into a failure.
