# test/

The application's pytest suite (`mise run test` runs it together with
`research/wz2025/tests`).

## Runs

`mise run check` runs three test tasks:

| Task | What it runs |
|---|---|
| `test` | every test except those marked `timing`, under coverage; writes `coverage.xml` for the app packages and `config_manager` (`[tool.coverage.run]` in `pyproject.toml`) |
| `timing` | the tests marked `@pytest.mark.timing`, wall-clock budgets of the privacy filter, untraced and after `test` has finished (tracing makes them miss their limits) |
| `diff-cover` | fails when less than 90 % of the app lines changed against `origin/main` are covered in `coverage.xml`; `test/`, `research/`, `eval/`, `scripts/` and `migrations/` are not counted |

A test with a wall-clock budget gets the `timing` marker. Its budget is never
relaxed to pass under coverage. Markers are strict: an unregistered one is an
error.

The pre-push hook runs `mise run test-fast` instead: the whole suite, timing
tests included, in one pass without coverage. Coverage and `diff-cover` are
checked by `mise run check` and in CI.

## PostgreSQL tests

Tests that need a database run against a real PostgreSQL server, never
against `config.json`: the shared fixtures in `conftest.py` read only the
`LCP_TEST_PG_HOST`, `LCP_TEST_PG_PORT`, `LCP_TEST_PG_USER` and
`LCP_TEST_PG_PASSWORD` environment variables, which default to the local
compose server (`127.0.0.1:55432`, user `postgres`, no password). Start it with
`mise run db-up` and stop it with `mise run db-down`.

| Fixture | Scope | What it gives |
|---|---|---|
| `pg_server` | session | connection kwargs without `dbname`; skips when the server is unreachable |
| `pg_database` | function | a factory: each call creates an empty database `lcp_test_<pid>_<hex>` and returns its kwargs; all are dropped after the test |
| `pg_module_database` | module | the same factory, databases dropped when the module ends |
| `pg_app_params` | module | a database with the app's full schema, built the way the app builds one (`database.migrate.upgrade()` applies the Alembic revisions, `database/schema/baseline.sql` first) |
| `pg_app_db` | function | a connected `Database` on that schema, `companies` and the tables referencing it truncated first |
| `pg_core_db` | function | a connected `Database` on that schema with every per-profile sent table dropped and the core tables emptied; the repository tests (`test_repository_<domain>.py`) use it |

`pg_server_params()` returns the same kwargs for code outside a fixture.

Never build `ConfigManager()` without a path in a test: it reads, and can
migrate and rewrite, the `config.json` of the current directory. Pass a path
under `tmp_path`, or `monkeypatch.chdir(tmp_path)` when the code under test
builds it. The `make_config` fixture does that: `make_config({"smtp": {...}})`
returns the app's real config object on a file of its own.

## The real profiles

In a source checkout `profiles/` next to `main.py` (the app-data folder) holds
the firms' real profile data. `profile_guard.py` adds an audit hook before the
first test that refuses every open, listing, creation, rename or removal of a
path in it (`ProfilesTouched`, before the file system is asked), and the
autouse fixture `_no_real_profiles` in `conftest.py` fails the test that tried,
even when its code swallowed the error. Code that builds a `ProfileManager` or
a `TemplateLoader()` without a folder of its own reads there: give it a folder
under `tmp_path` (or the bundled `templates/`), or stub the loading, e.g.
`monkeypatch.setattr(EmailWorker, "_load_profile_data", lambda _self: {})`.
A path checked with `exists()` first is not seen where the folder is missing
(a fresh checkout, CI); in a checkout with profiles the guard refuses it.
`PDFConfig` looks for `<app data>/profiles/<active>/` that way: a test of the
shipped PDF layout patches `shared.paths.get_app_data_dir` to an empty
`tmp_path`, so it gets the bundled `templates/default` and the default margins
(`test_address_company_name.py`, `test_address_name_wrapping.py`). A test that
scans the source walks `source_files.python_files()` (the files git tracks or
would track), not `ROOT.rglob`, which would list `.venv` and `profiles/`.
A bare name relative to a directory descriptor (`dir_fd`, or `os.open`, whose
event never reports one) is not judged: `shutil.rmtree` walks a tree that way on
Linux, e.g. the `profiles` folder of a settings backup; a walk into the real
folder starts with an event that names its path.
`test_profile_access.py` checks the guard.

## Strict mode

With `LCP_TEST_STRICT=1` (set in CI) every skip fails the run, so a missing
server or library cannot pass the gate unnoticed.

## Mutation testing

A one-off mutmut run over the send and filter decision code (December 2026)
is reported in `docs/mutation_2026-12.md`: the command, the per-module
numbers and every survivor left with its reason. It is not a gate; mutmut is
not in `requirements-dev.txt`. The report lists the tests it led to (most
are in the `test_*_edges.py` files).

## Other files

- `profile_guard.py` — the audit hook that keeps tests out of the real `profiles/` (see above).
- `source_files.py` — `python_files()`: the repository's `*.py` files as git lists them
  (tracked, and untracked ones `.gitignore` does not exclude), for the source scanners.
- `revision_ddl.py` — `create(conn, "SCHEDULED_DDL", ...)` runs statement
  groups of the Alembic baseline revision (or of a later one, `LATER_REVISIONS`:
  0002, 0003), for tests that build a minimal
  schema instead of the full one.

- `fixtures/` — synthetic sites and probes used by the WZ tests.
- `fixtures/pii_de/` — synthetic German website texts and HTML pages with their personal data marked, for the privacy filter (`test_pii_metrics.py`, `test_llm_pii_gate.py`, `test_pii_enrichment.py`: every enrichment call site sends what its policy lets through).
- `legacy_filter_engine.py`, `benchmark_filter_engine.py` — the old filter
  engine kept as a parity reference, and its benchmark.
